"""Group word observations, measure glyphs and emit linked bilingual cues."""

import math
import os
import re
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from fontTools.ttLib import TTCollection, TTFont
from PIL import ImageFont

from openscissors.captions import Cue, CueWord, Style
from openscissors.components import InspectionHint, Proposal, TaskRequest
from openscissors.edit import Captions
from openscissors.timing import FrameRange

_SENTENCE_END = (".", "?", "!", "…", "。", "！", "？")
_CLOSE_CHARS = set(",.;:!?%)]}»”’…。，；：！？、）】》」』")
_OPEN_CHARS = set("([{«“‘（【《「『")
_ABBREV = {
    "dr", "mr", "mrs", "ms", "prof", "sr", "jr", "st", "vs", "etc", "no",
    "fig", "eq", "inc", "ltd", "co", "u.s", "u.k", "e.g", "i.e", "a.m",
    "p.m", "ph.d",
}
_CURRENCY = {"$", "€", "£", "¥", "usd", "eur", "gbp", "jpy"}
_NUMBER = re.compile(r"^[+-]?(?:[$€£¥]\s*)?\d+(?:[.,:/]\d+)*(?:%|st|nd|rd|th)?$")
_UNITS = {
    "%", "percent", "kg", "g", "mg", "t", "km", "m", "cm", "mm", "mi", "ft",
    "in", "s", "ms", "sec", "secs", "min", "mins", "h", "hr", "hrs", "hours",
    "days", "years", "year", "million", "billion", "thousand", "mph", "km/h",
    "hz", "khz", "mhz", "ghz", "kb", "mb", "gb", "tb", "v", "w", "kw", "mah",
    "x", "°c", "°f", "degrees", "dollars", "euros",
}
_CJK_RANGE = (
    (0x2E80, 0x9FFF),
    (0xF900, 0xFAFF),
    (0xFE30, 0xFE4F),
    (0xFF00, 0xFFEF),
    (0x20000, 0x2FA1F),
)
_FONT_SUFFIXES = {".ttf", ".otf", ".ttc", ".otc"}
_MAX_SAMPLES = 250_000


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return any(start <= code <= end for start, end in _CJK_RANGE)


def _needs_space(previous: str, following: str) -> bool:
    if not previous or not following:
        return False
    if following[0] in _CLOSE_CHARS or following[0] in "，。！？；：、）":
        return False
    if previous[-1] in _OPEN_CHARS:
        return False
    if _is_cjk(previous[-1]) or _is_cjk(following[0]):
        return False
    if previous.endswith("—") or previous.endswith("–"):
        return False
    return True


def _join_words(parts, separator: str = " ") -> str:
    result = ""
    for raw in parts:
        text = (raw or "").strip()
        if not text:
            continue
        if not result:
            result = text
        elif separator == " " and _needs_space(result[-1], text[0]):
            result += " " + text
        elif separator == "" and _needs_space(result[-1], text[0]):
            result += " " + text
        else:
            result += text
    return result.strip()


def _clean_speaker(value) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"[,\r\n]+", " ", value).strip()


def _parse_terms(value, label: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = re.split(r"[,;\n]+", value)
    elif isinstance(value, list):
        parts = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError(f"{label} must contain strings")
            parts.append(item)
    else:
        raise ValueError(f"{label} must be a string or list of strings")
    return [part.strip() for part in parts if part.strip()]


def _protected_terms(ctx) -> list[str]:
    terms = []
    for raw, label in (
        (ctx.inputs.get("protected_terms"), "inputs.protected_terms"),
        (ctx.inputs.get("names"), "inputs.names"),
        (ctx.token("caption.protected_terms", None), "caption.protected_terms"),
    ):
        terms.extend(_parse_terms(raw, label))
    # Preserve order, drop exact duplicates.
    return list(dict.fromkeys(terms))


def _strip_token(text: str) -> str:
    return re.sub(r"^[^\w]+|[^\w]+$", "", text.casefold(), flags=re.UNICODE)


def _term_locks(texts: list[str], terms: list[str]) -> set[int]:
    normalized = [_strip_token(text) for text in texts]
    locks: set[int] = set()
    for term in terms:
        tokens = [_strip_token(part) for part in re.split(r"\s+", term.strip())]
        tokens = [token for token in tokens if token]
        if len(tokens) < 2:
            continue
        for start in range(len(texts) - len(tokens) + 1):
            if normalized[start : start + len(tokens)] == tokens:
                for position in range(start, start + len(tokens) - 1):
                    locks.add(position)
    return locks


def _boundary_locked(previous: str, following: str, term_locked: bool) -> bool:
    if term_locked:
        return True
    prev = previous.strip()
    nxt = following.strip()
    if not prev or not nxt:
        return False
    if nxt[0] in _CLOSE_CHARS or prev[-1] in _OPEN_CHARS:
        return True
    if prev.endswith("-"):
        return True
    if prev.endswith("."):
        core = prev.rstrip(".").casefold()
        if core in _ABBREV:
            return True
    if prev.casefold() in _CURRENCY:
        return True
    if _NUMBER.match(prev) and nxt.casefold().strip(".,;:") in _UNITS:
        return True
    if (
        prev[-1].isalnum()
        and nxt[0].isalnum()
        and prev[0].isupper()
        and nxt[0].isupper()
        and not prev.endswith(_SENTENCE_END)
    ):
        return True
    return False


def _ends_sentence(text: str) -> bool:
    return text.strip().endswith(_SENTENCE_END)


def _source_words(rows) -> tuple[CueWord, ...]:
    links = []
    seen = set()
    for row in rows:
        if row.get("kind") != "word":
            continue
        key = (row.get("observation"), row.get("asset"), row.get("source_start"), row.get("source_end"))
        if key in seen:
            continue
        seen.add(key)
        start = row.get("source_start")
        end = row.get("source_end")
        if start is None or end is None or end <= start:
            continue
        links.append(
            CueWord(
                observation=row["observation"],
                asset=row["asset"],
                start=start,
                end=end,
                text=row.get("text") or "",
            )
        )
    links.sort(key=lambda item: (item.start, item.end, item.observation, item.asset))
    return tuple(links)


def _group_word_rows(rows, params, fps, protected_terms):
    ordered = sorted(
        rows,
        key=lambda row: (
            int(row["start"]),
            int(row["end"]) if row.get("end") is not None else int(row["start"]),
            row.get("observation", ""),
            row.get("asset", ""),
        ),
    )
    texts = [str(row.get("text") or "") for row in ordered]
    locks = _term_locks(texts, protected_terms)
    max_gap = params.max_gap_ms * fps / 1000
    max_duration = params.max_duration_ms * fps / 1000
    groups = []
    current = []
    for index, row in enumerate(ordered):
        if not current:
            current = [row]
            continue
        previous = current[-1]
        prev_speaker = _clean_speaker(previous.get("speaker", ""))
        next_speaker = _clean_speaker(row.get("speaker", ""))
        speaker_change = (
            params.split_speakers
            and prev_speaker != next_speaker
            and bool(prev_speaker or next_speaker)
        )
        gap = int(row["start"]) - int(previous["end"])
        locked = _boundary_locked(
            str(previous.get("text") or ""),
            str(row.get("text") or ""),
            (index - 1) in locks,
        )
        hard = speaker_change
        if not locked:
            if gap > max_gap:
                hard = True
            elif params.split_on_punctuation and _ends_sentence(str(previous.get("text") or "")):
                hard = True
            elif len(current) >= params.max_words:
                hard = True
            elif int(row["end"]) - int(current[0]["start"]) > max_duration:
                hard = True
        if hard:
            groups.append(current)
            current = [row]
        else:
            current.append(row)
    if current:
        groups.append(current)
    phrases = []
    for group in groups:
        text = _join_words([str(row.get("text") or "") for row in group])
        if not text:
            continue
        start = min(int(row["start"]) for row in group)
        end = max(int(row["end"]) for row in group)
        if end <= start:
            end = start + 1
        phrases.append(
            {
                "span": FrameRange(start=start, end=end),
                "speaker": _clean_speaker(group[0].get("speaker", "")),
                "text": text,
                "source_words": _source_words(group),
                "observation_ids": [row.get("observation", "") for row in group],
                "keys": [text, " ".join(row.get("observation", "") for row in group), group[0].get("observation", "")],
            }
        )
    return phrases


def _group_speech_rows(rows, params, fps):
    ordered = sorted(
        rows,
        key=lambda row: (int(row["start"]), int(row["end"]) if row.get("end") is not None else int(row["start"]), row.get("observation", "")),
    )
    max_gap = params.max_gap_ms * fps / 1000
    max_duration = params.max_duration_ms * fps / 1000
    groups = []
    current = []
    for row in ordered:
        if not current:
            current = [row]
            continue
        previous = current[-1]
        prev_speaker = _clean_speaker(previous.get("speaker", ""))
        next_speaker = _clean_speaker(row.get("speaker", ""))
        speaker_change = (
            params.split_speakers
            and prev_speaker != next_speaker
            and bool(prev_speaker or next_speaker)
        )
        gap = int(row["start"]) - int(previous["end"])
        too_long = int(row["end"]) - int(current[0]["start"]) > max_duration
        if speaker_change or gap > max_gap or too_long or params.split_on_punctuation and _ends_sentence(str(previous.get("text") or "")):
            groups.append(current)
            current = [row]
        else:
            current.append(row)
    if current:
        groups.append(current)
    phrases = []
    for group in groups:
        text = _join_words([str(row.get("text") or "") for row in group])
        if not text:
            continue
        start = min(int(row["start"]) for row in group)
        end = max(int(row["end"]) for row in group)
        if end <= start:
            end = start + 1
        phrases.append(
            {
                "span": FrameRange(start=start, end=end),
                "speaker": _clean_speaker(group[0].get("speaker", "")),
                "text": text,
                "source_words": (),
                "observation_ids": [row.get("observation", "") for row in group],
                "keys": [text, " ".join(row.get("observation", "") for row in group), group[0].get("observation", "")],
            }
        )
    return phrases


def _translation_text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    if isinstance(value, dict) and "text" in value:
        return _translation_text(value["text"])
    raise ValueError("Caption translations must be strings or objects with a text field")


def _normalize_key(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().casefold()


def _translations(ctx, phrases):
    raw = ctx.inputs.get("translations")
    if raw is None and "secondary_texts" in ctx.inputs:
        raw = ctx.inputs["secondary_texts"]
    if raw is None:
        return [None] * len(phrases)
    if isinstance(raw, dict):
        normalized = {}
        for key, value in raw.items():
            if not isinstance(key, str):
                raise ValueError("inputs.translations keys must be strings")
            normalized[_normalize_key(key)] = value
        results = []
        for phrase in phrases:
            found = False
            value = None
            for key in phrase["keys"]:
                if not key:
                    continue
                if key in raw:
                    value = raw[key]
                    found = True
                    break
                lookup = _normalize_key(key)
                if lookup in normalized:
                    value = normalized[lookup]
                    found = True
                    break
            results.append(_translation_text(value) if found else None)
        return results
    if isinstance(raw, list):
        if len(raw) > len(phrases):
            raise ValueError(
                "inputs.translations list has more entries than generated phrases"
            )
        results = []
        for index in range(len(phrases)):
            if index < len(raw):
                results.append(_translation_text(raw[index]))
            else:
                results.append(None)
        return results
    raise ValueError("inputs.translations must be an object or list of strings")


def _token_bool(ctx, name, default):
    raw = ctx.token(name, default)
    if raw is None:
        return bool(default)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in ("true", "yes", "on", "1"):
            return True
        if lowered in ("false", "no", "off", "0", ""):
            return False
    raise ValueError(f"Token {name} must be a boolean")


def _token_number(ctx, name, default, low, high, integer=False):
    raw = ctx.token(name, default)
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise ValueError(f"Token {name} must be a number")
    if isinstance(raw, (int, float)):
        value = float(raw)
    elif isinstance(raw, str):
        try:
            value = float(raw.strip())
        except ValueError:
            raise ValueError(f"Token {name} must be a number") from None
    else:
        raise ValueError(f"Token {name} must be a number")
    if not math.isfinite(value):
        raise ValueError(f"Token {name} must be finite")
    if not low <= value <= high:
        raise ValueError(f"Token {name} must lie between {low} and {high}")
    if integer:
        if not float(value).is_integer():
            raise ValueError(f"Token {name} must be an integer")
        return int(value)
    return value


def _token_text(ctx, name, default):
    raw = ctx.token(name, default)
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise ValueError(f"Token {name} must be a string")
    value = raw.strip()
    if not value:
        raise ValueError(f"Token {name} must not be empty")
    return value


def _token_optional_file(ctx, name):
    raw = ctx.token(name, "")
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"Token {name} must be a path string")
    value = raw.strip()
    return value or None


@lru_cache(maxsize=256)
def _face_cmap(path: str, index: int):
    try:
        font = TTFont(path, fontNumber=index, lazy=True)
        try:
            best = ""
            try:
                best = font["name"].getBestFamilyName() or ""
            except Exception:
                best = ""
            cmap = font.getBestCmap() or {}
            return frozenset(cmap.keys()), str(best)
        finally:
            font.close()
    except Exception:
        return frozenset(), ""


def _font_search_dirs() -> tuple[Path, ...]:
    if sys.platform == "win32":
        candidates = []
        for key in ("WINDIR", "SystemRoot"):
            value = os.environ.get(key)
            if value:
                candidates.append(Path(value) / "Fonts")
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Microsoft" / "Windows" / "Fonts")
        if not candidates:
            candidates.append(Path("C:/Windows/Fonts"))
    elif sys.platform == "darwin":
        candidates = [
            Path("/System/Library/Fonts"),
            Path("/Library/Fonts"),
            Path.home() / "Library" / "Fonts",
        ]
    else:
        candidates = [
            Path("/usr/share/fonts"),
            Path("/usr/local/share/fonts"),
            Path.home() / ".local" / "share" / "fonts",
            Path.home() / ".fonts",
        ]
    seen = set()
    result = []
    for directory in candidates:
        try:
            resolved = directory.resolve()
        except OSError:
            continue
        if resolved in seen or not directory.is_dir():
            continue
        seen.add(resolved)
        result.append(directory)
    return tuple(result)


def _font_names(font) -> tuple[tuple[str, ...], str, bool, bool]:
    table = font.get("name")
    if table is None:
        return (), "", False, False
    try:
        primary = (table.getBestFamilyName() or "").strip()
    except Exception:
        primary = ""
    families = []
    seen = set()
    if primary:
        families.append(primary)
        seen.add(primary.casefold())
    for name_id in (16, 1):
        for record in table.names:
            if record.nameID != name_id:
                continue
            try:
                value = (record.toUnicode() or "").strip()
            except Exception:
                continue
            if not value or value.casefold() in seen:
                continue
            seen.add(value.casefold())
            families.append(value)
    style = ""
    for name_id in (17, 2):
        try:
            style = (table.getDebugName(name_id) or "").strip()
        except Exception:
            style = ""
        if style:
            break
    lowered = style.casefold()
    bold = any(token in lowered for token in ("bold", "black", "heavy"))
    italic = "italic" in lowered or "oblique" in lowered
    return tuple(families), primary or (families[0] if families else ""), bold, italic


@lru_cache(maxsize=1)
def _directory_entries():
    entries = []
    seen_files = set()
    for directory in _font_search_dirs():
        try:
            paths = sorted(directory.rglob("*"))
        except OSError:
            continue
        for path in paths:
            suffix = path.suffix.lower()
            if suffix not in _FONT_SUFFIXES or not path.is_file():
                continue
            try:
                key = path.resolve()
            except OSError:
                key = path
            if key in seen_files:
                continue
            seen_files.add(key)
            try:
                if suffix in {".ttc", ".otc"}:
                    with TTCollection(path, lazy=True) as collection:
                        for index, font in enumerate(collection.fonts):
                            families, primary, bold, italic = _font_names(font)
                            if families:
                                entries.append(
                                    (str(path), index, families, primary, bold, italic)
                                )
                else:
                    with TTFont(path, lazy=True) as font:
                        families, primary, bold, italic = _font_names(font)
                    if families:
                        entries.append((str(path), 0, families, primary, bold, italic))
            except Exception:
                continue
    entries.sort(key=lambda item: (item[0].casefold(), item[1]))
    return tuple(entries)


def _entry_sort_key(entry):
    family = entry[3].casefold()
    preferred = 0 if any(
        marker in family
        for marker in (
            "sans",
            "hei",
            "gothic",
            "noto",
            "wenquanyi",
            "arial",
            "helvetica",
            "segoe",
            "yahei",
            "simsun",
            "simhei",
            "dengxian",
            "jhenghei",
            "meiryo",
            "malgun",
            "mingliu",
            "kaiu",
        )
    ) else 1
    return (preferred, family, entry[0], entry[1])


def _directory_match(pattern: str):
    entries = _directory_entries()
    if not entries:
        return None
    family_pattern, _, options = pattern.partition(":")
    requested = family_pattern.strip().casefold()
    options = options.casefold()
    bold = "weight=bold" in options
    italic = "slant=italic" in options or "slant=oblique" in options

    matches = [
        entry
        for entry in entries
        if any(name.casefold() == requested for name in entry[2])
    ]
    if matches:
        chosen = min(
            matches,
            key=lambda entry: (
                entry[4] != bold,
                entry[5] != italic,
                entry[0].casefold(),
                entry[1],
            ),
        )
    else:
        chosen = min(
            entries,
            key=lambda entry: (
                _entry_sort_key(entry)[0],
                entry[4] != bold,
                entry[5] != italic,
                entry[3].casefold(),
                entry[0].casefold(),
                entry[1],
            ),
        )
    path, index, families, _primary, _bold, _italic = chosen
    return path, ", ".join(families), index, families


@lru_cache(maxsize=128)
def _fc_match(pattern: str):
    executable = shutil.which("fc-match")
    if executable:
        try:
            result = subprocess.run(
                [executable, "-f", "%{file}\n%{family}\n%{index}\n", pattern],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is not None:
            lines = result.stdout.splitlines()
            if len(lines) >= 2:
                path = lines[0].strip()
                if path and Path(path).is_file():
                    families = tuple(
                        part.strip() for part in lines[1].split(",") if part.strip()
                    )
                    try:
                        index = int(
                            (lines[2].strip() if len(lines) > 2 else "0") or 0
                        )
                    except ValueError:
                        index = 0
                    return path, lines[1].strip(), index, families
    return _directory_match(pattern)


@lru_cache(maxsize=1)
def _fc_entries():
    executable = shutil.which("fc-list")
    if not executable:
        entries = [
            (path, index, families, primary)
            for path, index, families, primary, _bold, _italic in _directory_entries()
        ]
        return tuple(sorted(entries, key=_entry_sort_key))
    try:
        result = subprocess.run(
            [executable, "-f", "%{file}\t%{family}\t%{index}\n"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    unique = {}
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) < 2:
            continue
        path = fields[0].strip()
        families = tuple(
            part.strip() for part in fields[1].split(",") if part.strip()
        )
        if not path or not families or not Path(path).is_file():
            continue
        try:
            index = int(fields[2].strip() if len(fields) > 2 and fields[2].strip() else 0)
        except ValueError:
            index = 0
        key = (path, index)
        if key not in unique:
            unique[key] = (path, index, families, families[0])
    return tuple(sorted(unique.values(), key=_entry_sort_key))


def _best_coverage(path: str, index: int, missing: tuple[int, ...]):
    best = None
    best_remaining = missing
    for entry in _fc_entries():
        if (entry[0], entry[1]) == (path, index):
            continue
        cmap, _ = _face_cmap(entry[0], entry[1])
        if not cmap:
            continue
        remaining = tuple(code for code in missing if code not in cmap)
        if len(remaining) < len(best_remaining):
            best = entry
            best_remaining = remaining
            if not remaining:
                break
    return best, best_remaining


def _choose_face(ctx, role, requested, font_file, font_index, bold, texts):
    candidates = [part.strip() for part in requested.split(",") if part.strip()]
    if not candidates:
        candidates = ["DejaVu Sans"]
    if font_file:
        base = Path(ctx.root).resolve()
        path = (base / font_file).resolve()
        if not path.is_relative_to(base):
            raise ValueError(
                f"Token caption.{role}_font_file must stay inside the project root"
            )
        if not path.is_file():
            raise ValueError(f"Font file not found: {font_file}")
        if path.suffix.lower() not in _FONT_SUFFIXES:
            raise ValueError("Caption font_file must be a TrueType or OpenType font")
        cmap, best_name = _face_cmap(str(path), font_index)
        if not cmap:
            raise ValueError(f"Invalid or unreadable font file: {font_file}")
        family = (best_name or candidates[0]).split(",")[0].strip()
        if not family or any(ch in family for ch in ",\r\n"):
            raise ValueError(f"Invalid font family in {font_file}")
        face = {
            "path": path,
            "index": font_index,
            "family": family,
            "requested": requested,
            "font_file": font_file,
            "fallback": None,
            "coverage_fallback": None,
            "missing_glyphs": [],
        }
    else:
        matched = None
        fallback_match = None
        for candidate in candidates:
            style_pattern = (
                f"{candidate}:weight={'bold' if bold else 'regular'}:slant=roman"
            )
            result = _fc_match(style_pattern)
            if result is None:
                continue
            if fallback_match is None:
                fallback_match = result
            if candidate.casefold() in [name.casefold() for name in result[3]]:
                matched = result
                break
        if matched is None:
            if fallback_match is None:
                raise ValueError(
                    f"No installed font matched '{requested}'; set caption.{role}_font_file "
                    "or install the font"
                )
            matched = fallback_match
        path, _family_line, index, families = matched
        family = families[0].strip() if families else candidates[0]
        if not family or any(ch in family for ch in ",\r\n"):
            raise ValueError(f"Invalid matched font family for '{requested}'")
        installed = family.casefold() in [name.casefold() for name in candidates]
        face = {
            "path": Path(path),
            "index": index,
            "family": family,
            "requested": requested,
            "font_file": None,
            "fallback": (
                None
                if installed
                else {
                    "stage": "family_missing",
                    "requested": requested,
                    "selected": family,
                }
            ),
            "coverage_fallback": None,
            "missing_glyphs": [],
        }
    joined = "".join(texts)
    cmap, _ = _face_cmap(str(face["path"]), face["index"])
    missing = sorted(
        {ord(ch) for ch in joined if not ch.isspace() and ord(ch) not in cmap}
    )
    if missing:
        candidate, remaining = _best_coverage(
            str(face["path"]), face["index"], tuple(missing)
        )
        if candidate is not None:
            path, index, families, family = candidate
            if not family or any(ch in family for ch in ",\r\n"):
                raise ValueError("Selected fallback font has an invalid family name")
            previous_family = face["family"]
            previous_file = face["font_file"]
            face.update(
                {
                    "path": Path(path),
                    "index": index,
                    "family": family,
                    "font_file": None,
                    "coverage_fallback": {
                        "stage": "glyph_coverage",
                        "requested_family": previous_family,
                        "selected_family": family,
                        "font_file_cleared": previous_file is not None,
                        "requested_codepoints": [f"U+{code:04X}" for code in missing],
                        "remaining_codepoints": [f"U+{code:04X}" for code in remaining],
                    },
                    "missing_glyphs": [chr(code) for code in remaining],
                }
            )
        else:
            face["coverage_fallback"] = {
                "stage": "unresolved",
                "requested_family": face["family"],
                "selected_family": face["family"],
                "requested_codepoints": [f"U+{code:04X}" for code in missing],
                "remaining_codepoints": [f"U+{code:04X}" for code in missing],
            }
            face["missing_glyphs"] = [chr(code) for code in missing]
    return face


@lru_cache(maxsize=64)
def _pillow_font(path: str, index: int, size: int):
    return ImageFont.truetype(path, size=size, index=index)


def _measure_function(face, size: int, scale_x: float = 100.0, spacing: float = 0.0):
    font = _pillow_font(str(face["path"]), int(face["index"]), int(size))
    missing_width = font.getlength("?")

    def measure(text: str) -> float:
        if not text:
            return 0.0
        width = font.getlength(text) * scale_x / 100.0
        if spacing:
            width += spacing * max(0, len(text) - 1)
        return float(width)

    def char_width(ch: str) -> float:
        try:
            return measure(ch)
        except Exception:
            return float(missing_width)

    return measure, char_width


def _protected_ranges(paragraph: str, terms: list[str]):
    lowered = paragraph.lower()
    ranges = []
    for term in terms:
        needle = term.strip().lower()
        if not needle:
            continue
        start = 0
        while True:
            position = lowered.find(needle, start)
            if position < 0:
                break
            ranges.append((position, position + len(needle)))
            start = position + max(1, len(needle))
    return ranges


def _atomize(paragraph: str):
    atoms = []
    index = 0
    pending_space = False
    length = len(paragraph)
    while index < length:
        ch = paragraph[index]
        if ch.isspace():
            pending_space = True
            while index < length and paragraph[index].isspace():
                index += 1
            continue
        start = index
        if ch in _CLOSE_CHARS or ch in _OPEN_CHARS or _is_cjk(ch):
            atom = ch
            index += 1
        else:
            index += 1
            while index < length:
                nxt = paragraph[index]
                if nxt.isspace() or nxt in _CLOSE_CHARS or nxt in _OPEN_CHARS or _is_cjk(nxt):
                    break
                index += 1
            atom = paragraph[start:index]
        atoms.append(
            {
                "text": atom,
                "start": start,
                "end": index,
                "space": pending_space,
            }
        )
        pending_space = False
    return atoms


def _atom_kind(atom: dict) -> str:
    text = atom["text"]
    if len(text) == 1 and text in _CLOSE_CHARS:
        return "close"
    if len(text) == 1 and text in _OPEN_CHARS:
        return "open"
    if _is_cjk(text[0]):
        return "cjk"
    return "word"


def _wrap_text(text: str, measure, char_width, max_width: float, terms: list[str]):
    def allowed_break(atom, kind, previous, previous_kind, term_ranges):
        if kind == "close":
            return False
        if previous_kind == "open":
            return False
        if previous_kind in _CURRENCY:
            return False
        if previous["text"].casefold() in _CURRENCY:
            return False
        if previous["text"].endswith("."):
            if previous["text"].rstrip(".").casefold() in _ABBREV:
                return False
        if _NUMBER.match(previous["text"]) and atom["text"].casefold().strip(".,;:") in _UNITS:
            return False
        if previous["text"].endswith("-"):
            return False
        for start, end in term_ranges:
            if start < atom["start"] < end:
                return False
        if atom["space"]:
            return True
        if previous_kind == "cjk" and kind in ("cjk", "word"):
            return True
        if previous_kind == "word" and kind == "cjk":
            return True
        if previous_kind == "close" and kind in ("cjk", "word"):
            return True
        return False

    lines = []
    for raw_paragraph in text.split("\n"):
        paragraph = re.sub(r"\s+", " ", raw_paragraph).strip()
        if not paragraph:
            continue
        atoms = _atomize(paragraph)
        if not atoms:
            continue
        term_ranges = _protected_ranges(paragraph, terms)
        groups = []
        previous = None
        current = None
        for atom in atoms:
            kind = _atom_kind(atom)
            if current is None:
                current = {
                    "text": atom["text"],
                    "sep": "",
                    "previous": atom,
                    "previous_kind": kind,
                    "start": atom["start"],
                }
                previous = atom
                previous_kind = kind
                continue

            if allowed_break(atom, kind, previous, previous_kind, term_ranges):
                groups.append(current)
                current = {
                    "text": atom["text"],
                    "sep": " " if atom["space"] else "",
                    "previous": atom,
                    "previous_kind": kind,
                    "start": atom["start"],
                }
            else:
                separator = " " if atom["space"] else ""
                current["text"] += separator + atom["text"]
                current["previous"] = atom
                current["previous_kind"] = kind
            previous = atom
            previous_kind = kind
        if current is not None:
            groups.append(current)

        def hard_split(value):
            pieces = []
            chunk = ""
            for ch in value:
                if chunk and measure(chunk + ch) > max_width + 1e-6:
                    pieces.append(chunk)
                    chunk = ch
                else:
                    chunk += ch
            if chunk:
                pieces.append(chunk)
            return pieces or [""]

        current_line = ""
        for group in groups:
            separator = group["sep"] if current_line else ""
            candidate = current_line + separator + group["text"]
            if not current_line:
                if measure(group["text"]) <= max_width + 1e-6:
                    current_line = group["text"]
                else:
                    pieces = hard_split(group["text"])
                    lines.extend(pieces[:-1])
                    current_line = pieces[-1]
            elif measure(candidate) <= max_width + 1e-6:
                current_line = candidate
            else:
                lines.append(current_line.rstrip())
                if measure(group["text"]) <= max_width + 1e-6:
                    current_line = group["text"]
                else:
                    pieces = hard_split(group["text"])
                    lines.extend(pieces[:-1])
                    current_line = pieces[-1]
        if current_line:
            lines.append(current_line.rstrip())
    if not lines:
        lines = [text.strip()]
    widths = [round(measure(line), 2) for line in lines]
    return lines, widths


def _occupied_region(seq, style, widths, line_count):
    line_height = style.size * 1.18
    block_width = max(widths or [0.0])
    block_height = line_count * line_height
    alignment = style.alignment
    if alignment in (1, 4, 7):
        left = 0.0
    elif alignment in (3, 6, 9):
        left = seq.width - block_width
    else:
        left = (seq.width - block_width) / 2.0
    if alignment in (1, 2, 3):
        bottom = seq.height - style.margin
        top = bottom - block_height
    elif alignment in (7, 8, 9):
        top = style.margin
        bottom = top + block_height
    else:
        top = (seq.height - block_height) / 2.0
        bottom = top + block_height
    left = max(0.0, min(float(seq.width), left))
    top = max(0.0, min(float(seq.height), top))
    right = max(left, min(float(seq.width), left + block_width))
    bottom = max(top, min(float(seq.height), bottom))
    return {
        "left": round(left, 2),
        "top": round(top, 2),
        "right": round(right, 2),
        "bottom": round(bottom, 2),
        "width": round(right - left, 2),
        "height": round(bottom - top, 2),
        "normalized": [
            round(left / seq.width, 4),
            round(top / seq.height, 4),
            round(right / seq.width, 4),
            round(bottom / seq.height, 4),
        ],
    }


def _style_spec(ctx, role, style_name, default_size, default_margin, texts):
    requested = _token_text(ctx, f"caption.{role}_font", "DejaVu Sans")
    font_file = _token_optional_file(ctx, f"caption.{role}_font_file")
    font_index = int(_token_number(ctx, f"caption.{role}_font_index", 0, 0, 10000, integer=True))
    bold = _token_bool(ctx, f"caption.{role}_bold", False)
    face = _choose_face(ctx, role, requested, font_file, font_index, bold, texts)
    size = int(_token_number(ctx, f"caption.{role}_size", default_size, 1, 2048, integer=True))
    margin = int(_token_number(ctx, f"caption.{role}_margin", default_margin, 0, 10000, integer=True))
    color = _token_text(ctx, f"caption.{role}_color", "#FFFFFF")
    outline_color = _token_text(ctx, "caption.outline_color", "#000000")
    outline = _token_number(ctx, "caption.outline_width", 3.0, 0.0, 30.0)
    shadow = _token_number(ctx, "caption.shadow", 1.0, 0.0, 100.0)
    shadow_color = _token_text(ctx, "caption.shadow_color", "#00000080")
    try:
        style = Style(
            name=style_name,
            font=face["family"],
            size=size,
            color=color,
            font_file=face["font_file"],
            font_index=face["index"] if face["font_file"] else 0,
            bold=bold,
            outline_color=outline_color,
            shadow=shadow,
            shadow_color=shadow_color,
            alignment=2,
            margin=margin,
            outline=outline,
        )
    except ValueError as exc:
        raise ValueError(f"Invalid caption style {style_name}: {exc}") from exc
    return style, face


def _existing_owned(existing):
    cue_ids = set()
    style_names = set()
    if existing is None:
        return cue_ids, style_names
    metadata = existing.metadata or {}
    raw_cues = metadata.get("cue_ids")
    if isinstance(raw_cues, list):
        cue_ids.update(str(item) for item in raw_cues if isinstance(item, str))
    raw_styles = metadata.get("style_names")
    if isinstance(raw_styles, list):
        style_names.update(str(item) for item in raw_styles if isinstance(item, str))
    for owned in existing.fields:
        tokens = owned.path.split("/")
        if len(tokens) >= 5 and tokens[0] == "sequences" and tokens[2] == "cues":
            cue_ids.add(tokens[3])
        elif len(tokens) >= 5 and tokens[0] == "sequences" and tokens[2] == "styles":
            style_names.add(tokens[3])
    return cue_ids, style_names


def _unique_cue_base(prefix: str, first_key: str, used: set[str]) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", first_key).strip("-.")
    stem = f"{prefix}-{cleaned}" if cleaned else prefix
    if not stem or not stem[0].isalnum() and stem[0] != "_":
        stem = f"{prefix}-cue"
    candidate = stem
    suffix = 2
    while f"{candidate}.primary" in used or f"{candidate}.secondary" in used:
        candidate = f"{stem}.{suffix}"
        suffix += 1
    return candidate


def _own_cue(ctx, seq_id, cue):
    dumped = cue.model_dump(mode="json")
    return [
        ctx.own(
            f"sequences/{seq_id}/cues/{cue.id}/{field}",
            dumped[field],
        )
        for field in Cue.model_fields
    ]


def _own_style(ctx, seq_id, style):
    dumped = style.model_dump(mode="json")
    return [
        ctx.own(
            f"sequences/{seq_id}/styles/{style.name}/{field}",
            dumped[field],
        )
        for field in Style.model_fields
    ]


def build(ctx):
    params = ctx.params
    seq = ctx.sequence
    fps = seq.fps
    project = ctx.project
    existing = ctx.existing
    tracks = ctx.tracks()
    report = ctx.observations(("word", "speech"), tracks=tracks)
    rows = report["occurrences"]
    words = [
        row
        for row in rows
        if row.get("kind") == "word" and str(row.get("text") or "").strip()
    ]
    speech = [
        row
        for row in rows
        if row.get("kind") == "speech" and str(row.get("text") or "").strip()
    ]
    protected_terms = _protected_terms(ctx)
    missing_words = False
    if words:
        phrases = _group_word_rows(words, params, fps, protected_terms)
    elif speech:
        phrases = _group_speech_rows(speech, params, fps)
        missing_words = True
    else:
        phrases = []
        missing_words = True
    analysis_assets = sorted(
        {
            clip.asset
            for track in seq.tracks
            if track.kind == "audio"
            for clip in track.clips
            if clip.enabled and project.asset(clip.asset).kind == "media"
        }
    )
    if not analysis_assets:
        analysis_assets = sorted(
            {
                clip.asset
                for track in seq.tracks
                for clip in track.clips
                if clip.enabled and project.asset(clip.asset).kind == "media"
            }
        )
    if not phrases:
        tasks = tuple(
            TaskRequest(
                kind="analysis",
                asset=asset,
                stream="audio",
                provider="word-timestamps",
                description="Detect word timings for bilingual captions.",
            )
            for asset in analysis_assets
        )
        hints = (
            InspectionHint(
                kind="fallback",
                reason=(
                    "No word or speech observations were available; bilingual captions were "
                    "not generated. Import a transcript or run word analysis and update."
                ),
                commands=("observe query --timeline --kind word", "analyze"),
                fallback=True,
                details={"assets": list(analysis_assets)},
            ),
        )
        return Proposal(
            operations=(),
            generated=(),
            tasks=tasks,
            affected=(),
            hints=hints,
            metadata={
                "cue_ids": [],
                "style_names": [],
                "phrases": 0,
                "fallback": "no_observations",
                "missing_observations": True,
            },
        )

    translations = _translations(ctx, phrases)
    primary_texts = [phrase["text"] for phrase in phrases]
    secondary_texts = [text for text in translations if text]
    missing_translation_indices = [
        index for index, text in enumerate(translations) if not text
    ]

    primary_style, primary_face = _style_spec(
        ctx, "primary", params.primary_style, 52, 108, primary_texts
    )
    secondary_style = None
    secondary_face = None
    if secondary_texts:
        secondary_style, secondary_face = _style_spec(
            ctx, "secondary", params.secondary_style, 38, 48, secondary_texts
        )

    owned_cues, owned_styles = _existing_owned(existing)
    if existing is None:
        owned_cues = set()
        owned_styles = set()
    base_cues = [
        cue for cue in seq.cues if cue.id is None or cue.id not in owned_cues
    ]
    base_styles = [style for style in seq.styles if style.name not in owned_styles]
    new_style_names = {primary_style.name}
    if secondary_style is not None:
        new_style_names.add(secondary_style.name)
    existing_style_names = {style.name for style in base_styles}
    for name in (primary_style.name, secondary_style.name if secondary_style else None):
        if name is None:
            continue
        if name in existing_style_names:
            raise ValueError(
                f"Caption style {name} already exists; choose another style name or remove it"
            )
    referenced_old_styles = {
        cue.style for cue in base_cues
    } | {
        part.style for cue in base_cues for part in cue.emphasis
    }
    dangling = sorted(
        (owned_styles - new_style_names).intersection(referenced_old_styles)
    )
    if dangling:
        raise ValueError(
            "Existing cues reference the previous generated caption style(s) "
            f"{', '.join(dangling)}; detach or retarget those cues before renaming styles"
        )

    measure_primary, char_primary = _measure_function(primary_face, primary_style.size)
    measure_secondary = None
    char_secondary = None
    if secondary_style is not None:
        measure_secondary, char_secondary = _measure_function(
            secondary_face, secondary_style.size
        )
    max_width = seq.width * params.line_width_fraction

    used_ids = {cue.id for cue in base_cues if cue.id is not None}
    generated_cues = []
    cue_metadata = []
    affected = []
    reading_hints = []
    overflow_lines = []
    font_warnings = []
    occupied_by_language = {"primary": [], "secondary": []}
    primary_style_info = {
        "name": primary_style.name,
        "font": primary_style.font,
        "requested_font": primary_face["requested"],
        "font_file": primary_style.font_file,
        "size": primary_style.size,
        "color": primary_style.color,
        "fallback": primary_face["fallback"],
        "coverage_fallback": primary_face["coverage_fallback"],
        "missing_glyphs": primary_face["missing_glyphs"],
    }
    secondary_style_info = None
    if secondary_style is not None:
        secondary_style_info = {
            "name": secondary_style.name,
            "font": secondary_style.font,
            "requested_font": secondary_face["requested"],
            "font_file": secondary_style.font_file,
            "size": secondary_style.size,
            "color": secondary_style.color,
            "fallback": secondary_face["fallback"],
            "coverage_fallback": secondary_face["coverage_fallback"],
            "missing_glyphs": secondary_face["missing_glyphs"],
        }

    def record_cue(phrase, language, text, lines, widths, style, box, base_id):
        cue_id = f"{base_id}.{language}"
        if cue_id in used_ids:
            raise ValueError(f"Duplicate generated caption cue ID: {cue_id}")
        used_ids.add(cue_id)
        span = phrase["span"]
        display = "\n".join(lines)
        cue = Cue(
            id=cue_id,
            span=span,
            text=display,
            style=style.name,
            speaker=phrase["speaker"],
            source_words=phrase["source_words"],
        )
        generated_cues.append(cue)
        affected.append(span)
        seconds = span.length / float(fps)
        chars = len(re.sub(r"\s+", "", display))
        cps = chars / seconds if seconds > 0 else 0.0
        entry = {
            "id": cue_id,
            "phrase": base_id,
            "language": language,
            "style": style.name,
            "span": span.model_dump(mode="json"),
            "text": display,
            "lines": len(lines),
            "line_texts": lines,
            "line_widths": widths,
            "block_width": round(max(widths or [0.0]), 2),
            "reading": {
                "characters": chars,
                "seconds": round(seconds, 4),
                "chars_per_second": round(cps, 3),
                "over_limit": cps > params.max_reading_cps,
            },
            "occupied_region": box,
            "source_observations": [
                word.observation for word in phrase["source_words"]
            ],
            "translation_present": language == "primary" or bool(text),
        }
        cue_metadata.append(entry)
        if len(lines) > params.max_lines:
            overflow_lines.append({"cue": cue_id, "lines": len(lines), "limit": params.max_lines})
        if cps > params.max_reading_cps:
            reading_hints.append(
                {
                    "cue": cue_id,
                    "chars_per_second": round(cps, 2),
                    "limit": params.max_reading_cps,
                }
            )
        return cue

    missing_translation_details = []
    for index, phrase in enumerate(phrases):
        base_id = _unique_cue_base(
            params.cue_prefix,
            phrase["observation_ids"][0] if phrase["observation_ids"] else f"cue{index + 1}",
            used_ids,
        )
        primary_lines, primary_widths = _wrap_text(
            phrase["text"], measure_primary, char_primary, max_width, protected_terms
        )
        primary_box = _occupied_region(
            seq, primary_style, primary_widths, len(primary_lines)
        )
        record_cue(
            phrase,
            "primary",
            phrase["text"],
            primary_lines,
            primary_widths,
            primary_style,
            primary_box,
            base_id,
        )
        occupied_by_language["primary"].append(primary_box)
        translation = translations[index]
        if translation and secondary_style is not None:
            secondary_lines, secondary_widths = _wrap_text(
                translation,
                measure_secondary,
                char_secondary,
                max_width,
                protected_terms,
            )
            secondary_box = _occupied_region(
                seq, secondary_style, secondary_widths, len(secondary_lines)
            )
            record_cue(
                phrase,
                "secondary",
                translation,
                secondary_lines,
                secondary_widths,
                secondary_style,
                secondary_box,
                base_id,
            )
            occupied_by_language["secondary"].append(secondary_box)
        elif not translation:
            missing_translation_details.append(
                {
                    "phrase": base_id,
                    "text": phrase["text"],
                    "keys": phrase["keys"],
                }
            )

    styles = [primary_style]
    if secondary_style is not None:
        styles.append(secondary_style)

    generated = []
    for cue in generated_cues:
        generated.extend(_own_cue(ctx, seq.id, cue))
    for style in styles:
        generated.extend(_own_style(ctx, seq.id, style))

    operation = Captions(
        sequence=seq.id,
        cues=tuple([*base_cues, *generated_cues]),
        styles=tuple([*base_styles, *styles]),
    )

    hints = []
    tasks = []
    if missing_words:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason=(
                    "No word observations were available; speech regions were used as phrase "
                    "cues without word-level provenance links."
                ),
                commands=("observe query --timeline --kind word",),
                fallback=True,
                details={"phrases": len(phrases)},
            )
        )
        for asset in analysis_assets:
            tasks.append(
                TaskRequest(
                    kind="analysis",
                    asset=asset,
                    stream="audio",
                    provider="word-timestamps",
                    description="Detect word timings for linked bilingual captions.",
                )
            )
    if missing_translation_indices:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason=(
                    "Secondary translations are missing for some phrases; primary cues were "
                    "generated for every phrase and secondary cues only where translations exist."
                ),
                commands=("captions list",),
                fallback=True,
                details={
                    "missing": len(missing_translation_indices),
                    "total": len(phrases),
                },
            )
        )
    font_fallback_details = []
    for role, info in (("primary", primary_style_info), ("secondary", secondary_style_info)):
        if info is None:
            continue
        if info["fallback"] or info["coverage_fallback"]:
            font_fallback_details.append({"role": role, **{
                "font": info["font"],
                "requested_font": info["requested_font"],
                "fallback": info["fallback"],
                "coverage_fallback": info["coverage_fallback"],
            }})
        if info["missing_glyphs"]:
            font_warnings.append(
                {
                    "role": role,
                    "style": info["name"],
                    "missing_glyphs": info["missing_glyphs"],
                }
            )
    if font_fallback_details:
        hints.append(
            InspectionHint(
                kind="fallback",
                reason=(
                    "Requested caption fonts were missing or lacked required glyphs; installed "
                    "fallback fonts were selected and recorded for review."
                ),
                commands=("captions export --format ass", "inspect captions"),
                fallback=True,
                details={"fallbacks": font_fallback_details},
            )
        )
    if font_warnings:
        hints.append(
            InspectionHint(
                kind="review",
                reason=(
                    "Some caption characters have no installed glyph coverage; replace them "
                    "with supported characters or install a covering font."
                ),
                commands=("captions export --format ass",),
                fallback=False,
                details={"missing_glyphs": font_warnings},
            )
        )
    # Detect primary/secondary blocks overlapping for the same phrase.
    overlaps = []
    for primary_box in occupied_by_language["primary"]:
        for secondary_box in occupied_by_language["secondary"]:
            overlap_x = min(primary_box["right"], secondary_box["right"]) - max(
                primary_box["left"], secondary_box["left"]
            )
            overlap_y = min(primary_box["bottom"], secondary_box["bottom"]) - max(
                primary_box["top"], secondary_box["top"]
            )
            if overlap_x > 0 and overlap_y > 0:
                overlaps.append(
                    {
                        "primary": primary_box,
                        "secondary": secondary_box,
                    }
                )
                break
    if overflow_lines or reading_hints or overlaps:
        hints.append(
            InspectionHint(
                kind="review",
                reason=(
                    "Caption lines exceed the advisory line or reading-speed limit, or the two "
                    "language blocks overlap; adjust style sizes/margins or phrase grouping."
                ),
                commands=("inspect captions --scope bounds", "inspect sheet"),
                fallback=False,
                details={
                    "line_overflow": overflow_lines[:32],
                    "reading": reading_hints[:32],
                    "overlaps": len(overlaps),
                },
            )
        )
    inspect_range = None
    if affected:
        inspect_range = FrameRange(
            start=min(span.start for span in affected),
            end=max(span.end for span in affected),
        )
    hints.append(
        InspectionHint(
            kind="inspect",
            reason=(
                "Review measured glyph widths, wrapped line bounds, reading time, occupied "
                "regions and source-word links; edit cue text directly or override style tokens."
            ),
            commands=("inspect captions --scope bounds", "inspect sheet"),
            range=inspect_range,
            details={
                "cues": len(generated_cues),
                "styles": [style.name for style in styles],
                "phrases": len(phrases),
                "word_links": sum(len(cue.source_words) for cue in generated_cues),
                "occupied_regions": {
                    "primary": occupied_by_language["primary"],
                    "secondary": occupied_by_language["secondary"],
                },
                "reading": [
                    {
                        "cue": item["id"],
                        "chars_per_second": item["reading"]["chars_per_second"],
                    }
                    for item in cue_metadata
                ],
            },
        )
    )

    metadata = {
        "cue_ids": [cue.id for cue in generated_cues],
        "style_names": [style.name for style in styles],
        "cue_count": len(generated_cues),
        "style_count": len(styles),
        "phrases": len(phrases),
        "cues": cue_metadata,
        "styles": {
            "primary": primary_style_info,
            "secondary": secondary_style_info,
        },
        "word_links": sum(len(cue.source_words) for cue in generated_cues),
        "missing_translations": missing_translation_details,
        "font_fallbacks": font_fallback_details,
        "line_overflow": overflow_lines,
        "reading_warnings": reading_hints,
        "block_overlaps": len(overlaps),
        "protected_terms": protected_terms,
        "line_width_pixels": round(max_width, 2),
        "fallback": "speech_regions" if missing_words else None,
    }
    return Proposal(
        operations=(operation,),
        generated=tuple(generated),
        tasks=tuple(tasks),
        affected=tuple(affected),
        hints=tuple(hints),
        metadata=metadata,
    )
