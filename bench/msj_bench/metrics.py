"""Deterministic lexical diagnostics, not a semantic truth oracle."""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
import json
import re
import unicodedata
from typing import Any, Final, NamedTuple, Never

import jiwer
from jsonschema import Draft202012Validator

from .backends import Generation
from .tasks import compile_schema, extraction_schema, REVIEW_SCHEMA

STOPWORDS: Final = frozenset("""a an the and or but if then than so as at by for from in into of on onto to up with
i me my mine we us our ours you your yours he him his she her hers it its they them their theirs
this that these those am is are was were be been being do does did have has had will would
can could shall should may might must not no yes very just really also about again all any
each both some such there here what which who whom when where why how more most much many
one own same other only out over under through too well im ive id dont didnt isnt wasnt
um uh er ah hmm like actually basically literally okay ok kind sort mean know wait
""".split())
WORD_RE: Final = re.compile(r"[^\W_]+(?:[.'’/-][^\W_]+)*", re.UNICODE)
NUMBER_RE: Final = re.compile(r"(?<!\w)[+-]?\d+(?:[.,:/-]\d+)*(?:%|°[CF])?", re.UNICODE)
VERSION_RE: Final = re.compile(r"\b[vV]\d+(?:\.\d+)*\b")
DATE_WORD_RE: Final = re.compile(
    r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"january|february|march|april|may|june|july|august|september|october|november|december)\b",
    re.IGNORECASE,
)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    chars: list[str] = []
    for index, char in enumerate(text):
        if char in {"'", "’"}:
            continue
        decimal = char == "." and index > 0 and index + 1 < len(text) and text[index - 1].isdigit() and text[index + 1].isdigit()
        chars.append(char if decimal or unicodedata.category(char)[0] in {"L", "N", "M"} else " ")
    return " ".join("".join(chars).split())


def stt_metrics(reference: str, output: str) -> dict[str, float]:
    source, candidate = normalize(reference), normalize(output)
    # jiwer 4 defines insertion counts for an empty reference, including empty/empty.
    return {"wer": float(jiwer.wer(source, candidate)), "cer": float(jiwer.cer(source, candidate))}


def content_terms(text: str) -> frozenset[str]:
    return frozenset(word for word in normalize(text).split() if word not in STOPWORDS)


METRICS_VERSION: Final = 8

NUMBER_WORDS: Final = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen twenty".split())} | {
    "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
    "hundred": 100, "thousand": 1000}
THOUSANDS_SEP_RE: Final = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
MONTHS: Final = ("january", "february", "march", "april", "may", "june", "july", "august", "september",
                 "october", "november", "december")
MONTH_ABBREVIATIONS: Final = {name[:3]: name for name in MONTHS} | {"sept": "september"}
# Canonical unit -> spellings that mean the same thing directly after a number.
_UNIT_SPELLINGS: Final = {
    "v": "volt volts", "mv": "millivolt millivolts", "a": "amp amps ampere amperes",
    "ma": "milliamp milliamps milliampere milliamperes", "μa": "ua microamp microamps microampere microamperes",
    "mah": "milliamp-hours", "w": "watt watts", "mw": "milliwatt milliwatts",
    "hz": "hertz", "khz": "kilohertz", "mhz": "megahertz",
    "s": "sec secs second seconds", "ms": "msec millisecond milliseconds", "μs": "us microsecond microseconds",
    "min": "mins minute minutes", "h": "hr hrs hour hours", "day": "days", "week": "weeks wk wks",
    "month": "months", "year": "years yr yrs",
    "%": "percent pct", "$": "dollar dollars usd bucks",
    "m": "meter meters metre metres", "km": "kilometer kilometers kilometre kilometres",
    "cm": "centimeter centimeters centimetre centimetres", "mm": "millimeter millimeters millimetre millimetres",
    "g": "gram grams", "kg": "kilogram kilograms", "mg": "milligram milligrams",
    "l": "liter liters litre litres", "ml": "milliliter milliliters millilitre millilitres",
    "kb": "kilobyte kilobytes", "mb": "megabyte megabytes", "gb": "gigabyte gigabytes", "tb": "terabyte terabytes",
    "ω": "ohm ohms", "kω": "kohm kohms kilohm kilohms", "pf": "picofarad picofarads", "nf": "nanofarad nanofarads",
    "μf": "uf microfarad microfarads", "db": "decibel decibels", "°c": "celsius c", "°f": "fahrenheit f",
}
UNIT_ALIASES: Final = {alias: unit for unit, names in _UNIT_SPELLINGS.items() for alias in (unit, *names.split())}
SIGN_WORD_RE: Final = re.compile(r"\b(?:minus|negative)\s+(?=\d)", re.IGNORECASE)
PLUS_WORD_RE: Final = re.compile(r"(?:\bplus\s+|(?<!\w)\+)(?=\d)", re.IGNORECASE)
CURRENCY_RE: Final = re.compile(r"\$\s?(\d+(?:\.\d+)?)")
CLOCK_RE: Final = re.compile(r"\b(\d{1,2}):(\d{2})\s*([ap])(?:m\b|\.m\.)", re.IGNORECASE)
ISO_DATE_RE: Final = re.compile(r"(?<![\w-])(\d{4})-(\d{2})-(\d{2})(?![\w-])")
TOKEN_RE: Final = re.compile(r"\d{4}-\d{2}-\d{2}(?![\w-])|(?<![\w.])-?\d+(?:[.:]\d+)*|\d+(?:[.:]\d+)*|[%$°]|[^\W\d_]+")
POSSESSIVE_S_RE: Final = re.compile(r"(?<=\w)['\u2019]s\b")
APOSTROPHE_RE: Final = re.compile(r"['\u2019]")
NOT_CONTRACTION_RE: Final = re.compile(r"n['\u2019]t\b")  # "wasn't" -> "was not", so a negation stays a token
CLOCK_TOKEN_RE: Final = re.compile(r"(\d{1,2}):(\d{2})")
PLAIN_NUMBER_RE: Final = re.compile(r"-?\d+(?:\.\d+)?")


def _plain_number(text: str) -> str:
    """Canonical spelling of an integer or decimal ("18.50" == "18.5", "007" == "7"); other strings pass through."""
    if not PLAIN_NUMBER_RE.fullmatch(text):
        return text
    sign = "-" if text.startswith("-") else ""
    whole, _, fraction = text.lstrip("-").partition(".")
    fraction = fraction.rstrip("0")
    return sign + (whole.lstrip("0") or "0") + (f".{fraction}" if fraction else "")


def _clock_24h(match: re.Match[str]) -> str:
    hour = int(match.group(1)) % 12 + (12 if match.group(3).casefold() == "p" else 0)
    return f"{hour}:{match.group(2)}"


def _presubstitute(text: str) -> str:
    """Rewrite spoken or locale number forms to one spelling ("minus 10" -> "-10", "$5" -> "5 $", "2:30 pm" -> "14:30")."""
    # U+2212 MINUS SIGN is a sign like "-"; NFKC leaves it alone.
    text = unicodedata.normalize("NFKC", text).replace("\u2212", "-")
    text = THOUSANDS_SEP_RE.sub("", text)
    text = PLUS_WORD_RE.sub("", SIGN_WORD_RE.sub("-", text))
    return CLOCK_RE.sub(_clock_24h, CURRENCY_RE.sub(r"\1 $", text))


def canonical_tokens(text: str) -> tuple[str, ...]:
    """Tokens in which equivalent renderings of a quantity compare equal.

    "52 percent" == "52%", "minus 10 C" == "-10 °C", "3.3V" == "3.3 volts", "six" == "6", "$18.50" ==
    "18.50 dollars", "2026-11-18" == "18 November 2026", "2nd" == "2". Letters and digits are separate tokens.
    """
    text = APOSTROPHE_RE.sub("", POSSESSIVE_S_RE.sub("", NOT_CONTRACTION_RE.sub(" not", _presubstitute(text).casefold())))
    raw: list[str] = []
    for token in TOKEN_RE.findall(text):
        iso = ISO_DATE_RE.fullmatch(token)
        if iso and 1 <= int(iso.group(2)) <= 12:
            raw.extend((str(int(iso.group(3))), MONTHS[int(iso.group(2)) - 1], iso.group(1)))
        else:
            raw.append(token)
    tokens: list[str] = []
    word_number = False  # the previous token came from a number word, so "twenty" + "five" can combine
    index = 0
    while index < len(raw):
        token, following = raw[index], raw[index + 1: index + 3]
        previous_numeric = bool(tokens) and tokens[-1][-1].isdigit()
        index += 1
        if token == "per":
            continue
        if token[0].isdigit() or token[0] == "-":
            clock = CLOCK_TOKEN_RE.fullmatch(token)
            if clock:
                token = f"{int(clock.group(1))}:{clock.group(2)}"
            tokens.append(_plain_number(token))
            word_number = False
            continue
        if token in NUMBER_WORDS:
            value = NUMBER_WORDS[token]
            if word_number and tokens[-1].isdigit():
                last = int(tokens[-1])
                combined = (last + value if value < 10 <= last < 100 and last % 10 == 0 else
                            last * value if value in (100, 1000) and last < value else None)
                if combined is not None:
                    tokens[-1] = str(combined)
                    continue
            elif value == 1000 and previous_numeric and tokens[-1].isdigit() and int(tokens[-1]) < 1000:
                tokens[-1] = str(int(tokens[-1]) * 1000)
                continue
            tokens.append(str(value))
            word_number = True
            continue
        word_number = False
        if previous_numeric:
            if token in {"st", "nd", "rd", "th"}:
                continue
            if token in {"degrees", "degree", "°"} and following and following[0] in {"c", "celsius", "f", "fahrenheit"}:
                tokens.append(UNIT_ALIASES[following[0]])
                index += 1
                continue
        # Spelled-out unit words are canonical anywhere; one- and two-letter symbols only directly after a number.
        if token in UNIT_ALIASES and (previous_numeric or len(token) >= 3):
            tokens.append(UNIT_ALIASES[token])
            continue
        neighbour_numeric = previous_numeric or bool(following) and following[0][0].isdigit()
        if neighbour_numeric and token in MONTH_ABBREVIATIONS:
            token = MONTH_ABBREVIATIONS[token]
        elif len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us", "is")) and token not in STOPWORDS:
            token = token[:-1]  # "310 million rows" == "310 million row"
        tokens.append(token)
    return tuple(tokens)


def phrase_present(phrase: tuple[str, ...], tokens: tuple[str, ...], *, slack: int = 3,
                   pairs: Sequence[tuple[str, ...]] = ()) -> bool:
    """True when every phrase token occurs, in any order, inside one window of len(phrase) + slack tokens,
    and every pair in pairs is adjacent inside that same window."""
    wanted = set(phrase)
    if not wanted:
        return False
    width = len(phrase) + slack if len(wanted) > 1 else 1
    for start in range(len(tokens)):
        window = tokens[start: start + width]
        if wanted <= set(window) and all(_adjacent(pair, window) for pair in pairs):
            return True
    return False


CANONICAL_UNITS: Final = frozenset(UNIT_ALIASES.values())
NEGATORS: Final = frozenset({"not", "no", "never"})


def _quantity_anchors(tokens: tuple[str, ...]) -> list[tuple[str, ...]]:
    """Each number in a phrase with the unit or noun that follows it ("2 mA" -> ("2", "ma"))."""
    anchors: list[tuple[str, ...]] = []
    for index, token in enumerate(tokens):
        if token[-1].isdigit():
            following = tokens[index + 1] if index + 1 < len(tokens) else ""
            anchors.append((token, following) if following and following not in STOPWORDS and not following[-1].isdigit() else (token,))
    return anchors


def _adjacent(anchor: tuple[str, ...], tokens: Sequence[str]) -> bool:
    """A one-token anchor is present; a pair is two neighbouring tokens in either order ("18 November" == "November 18")."""
    if len(anchor) == 1:
        return anchor[0] in tokens
    return any({tokens[i], tokens[i + 1]} == set(anchor) for i in range(len(tokens) - 1))


def _fact_tokens(fact: str) -> tuple[str, ...]:
    """Content tokens of a fact. Negators are content: "did not merge" is a different fact from "merge"."""
    tokens = canonical_tokens(fact)
    content = tuple(token for token in tokens if token not in STOPWORDS or token in NEGATORS)
    return content or tokens


def fact_present(fact: str, output_tokens: tuple[str, ...]) -> bool:
    """A fact's tokens must share one window, and each of its numbers must sit next to its own unit:
    "12 mm" is not present in "12 cm error, 3 mm drift"."""
    units = [anchor for anchor in _quantity_anchors(canonical_tokens(fact)) if len(anchor) == 2 and anchor[1] in CANONICAL_UNITS]
    return phrase_present(_fact_tokens(fact), output_tokens, pairs=units)


CLAIM_SPLIT_RE: Final = re.compile(r"(?<=[.!?;])\s+")
POSSESSIVE_RE: Final = re.compile(r"(?:'|\u2019)(?:s|ll|m|re|ve|d|t)$", re.IGNORECASE)
SENTENCE_START_RE: Final = re.compile(r"(?:(?:^|\n)\s*(?:[-*]|\d+\.)?\s*|[.!?:;]\s+|[\"\u201c\u2018\[(]\s*)$")
MARKDOWN_MARKUP_RE: Final = re.compile(r"\*\*|__|^[ \t]*#{1,6}[ \t]+", re.MULTILINE)
NUMERIC_PREFIX_RE: Final = re.compile(r"\d+(?:[.,:]\d+)*")
MONTH_CONTEXT_RE: Final = re.compile(r"(?:\d(?:st|nd|rd|th)?,?\s+|\b(?:in|of|since|until|by|from|during|last|next|this|early|late|mid)\s+)$",
                                     re.IGNORECASE)


def _unsupported_names(output: str, source_words: set[str]) -> set[str]:
    """Capitalized tokens absent from the source, ignoring possessives and ordinary sentence-initial words.

    A unit glued to its number ("1.5L") and a unit symbol for a spelled-out source unit ("V" for "volts")
    are not names. A hyphen or slash compound is judged part by part.
    """
    source_units = {UNIT_ALIASES.get(word, word) for word in source_words}
    # Markdown emphasis and heading markers ("**Done:**", "## Open") would hide a sentence start.
    output = MARKDOWN_MARKUP_RE.sub("", output)

    def supported(part: str) -> bool:
        folded = part.casefold()
        return (not any(c.isupper() for c in part) or part.isnumeric() or folded in source_words or folded in STOPWORDS
                or UNIT_ALIASES.get(folded) in source_units or MONTH_ABBREVIATIONS.get(folded) in source_words)

    found: set[str] = set()
    for match in WORD_RE.finditer(output):
        shown = POSSESSIVE_RE.sub("", match.group())
        # An identifier the source prints the same way ("unit 4C", "flat 2B") is the source's own word.
        if shown.casefold() in source_words:
            continue
        prefix = NUMERIC_PREFIX_RE.match(shown)
        token = shown[prefix.end():].lstrip(".-/") if prefix else shown
        if not token or not any(c.isupper() for c in token) or supported(token):
            continue
        parts = [part for part in re.split(r"[/-]", token) if part]
        # Every capitalized part of a compound needs support ("Acme/Initech"); lowercase suffixes ("Go-based") do not.
        unsupported = [part for part in parts if not supported(part)]
        if not unsupported:
            continue
        sentence_initial = SENTENCE_START_RE.search(output[: match.start()]) is not None
        if sentence_initial and all(part[1:].islower() for part in parts):
            continue
        found.update([shown] if len(parts) == 1 else unsupported)
    return found


@dataclass(frozen=True)
class _SourceNumbers:
    """What a source supports numerically.

    values: numbers as stated, sign included ("-10" does not support "10"), plus the years of ISO dates.
    date_days: days of ISO dates, which support a date rendering but never a bare count. months: month
    numbers of its dates.
    sentences: the values of each source sentence, for judging an output range.
    """
    values: frozenset[str]
    date_days: frozenset[str]
    months: frozenset[int]
    sentences: tuple[frozenset[str], ...]


def _stated_values(text: str) -> set[str]:
    values: set[str] = set()
    for match in NUMBER_RE.finditer(text):
        core = _number_core(match.group())
        # A stated range or fraction ("5-10") also states its parts.
        values |= {core, *(_plain_number(part) for part in re.split(r"[-/]", core.lstrip("-")) if part and core.lstrip("-") != part)}
    return values | {token for token in canonical_tokens(text) if token[-1].isdigit()}


def _source_numbers(source: str) -> _SourceNumbers:
    dates = [match for match in ISO_DATE_RE.finditer(source) if 1 <= int(match.group(2)) <= 12]
    undated = ISO_DATE_RE.sub(" ", source)
    tokens = canonical_tokens(undated)
    # "may" as a token is usually the verb; the month counts only through _date_words or an ISO date.
    months = {MONTHS.index(token) + 1 for token in tokens if token in MONTHS and token != "may"}
    months |= {int(match.group(2)) for match in dates}
    months |= {5} if any(word == "May" for word in _date_words(source)) else set()
    return _SourceNumbers(
        frozenset(_stated_values(undated) | {match.group(1) for match in dates}),
        frozenset(str(int(match.group(3))) for match in dates),
        frozenset(months),
        tuple(frozenset(_stated_values(sentence)) for sentence in CLAIM_SPLIT_RE.split(undated) if sentence.strip()))


def _number_core(text: str) -> str:
    """A number without unit suffix or plus sign, in canonical spelling ("52%" -> "52", "+2" -> "2")."""
    return _plain_number(re.sub(r"(?:%|°[CFcf])$", "", text).lstrip("+"))


MONTH_WORD: Final = r"(?:" + "|".join((*MONTHS, *MONTH_ABBREVIATIONS)) + r")\b\.?"
DATE_BEFORE_RE: Final = re.compile(MONTH_WORD + r",?\s+(?:the\s+)?(?:\d{1,2}(?:st|nd|rd|th)?,?\s+)?$", re.IGNORECASE)
DATE_AFTER_RE: Final = re.compile(r"(?:st|nd|rd|th)?,?\s+(?:of\s+)?" + MONTH_WORD, re.IGNORECASE)


def _number_supported(output: str, match: re.Match[str], source: _SourceNumbers) -> bool:
    core = _number_core(match.group())
    if core in source.values:
        return True
    iso = ISO_DATE_RE.fullmatch(core)
    if iso:
        days = source.values | source.date_days
        return iso.group(1) in source.values and str(int(iso.group(3))) in days and (
            int(iso.group(2)) in source.months or str(int(iso.group(2))) in source.values)
    if core in source.date_days:
        # The day of a source date, written next to a month ("18 November 2026", "Nov 18").
        return bool(DATE_BEFORE_RE.search(output[: match.start()]) or DATE_AFTER_RE.match(output[match.end():]))
    parts = {_plain_number(part) for part in re.split(r"[-/]", core.lstrip("-")) if part}
    if len(parts) < 2:
        return False
    # A numeric rendering of a source date ("18/11/2026"), else a range or fraction ("5-10", "3/4"), which
    # needs one source sentence that states all its parts.
    date_numbers = source.date_days | {str(month) for month in source.months} | {v for v in source.values if len(v) == 4}
    return bool(source.date_days) and parts <= date_numbers or any(parts <= sentence for sentence in source.sentences)


def _date_words(text: str) -> set[str]:
    """Weekday and month words as written. "may" is usually the modal verb, so it counts as a month only
    when capitalized next to a day or year, or after a date preposition."""
    return {m.group() for m in DATE_WORD_RE.finditer(text)
            if m.group().casefold() != "may" or (m.group() == "May" and (
                MONTH_CONTEXT_RE.search(text[: m.start()]) or re.match(r",?\s+\d", text[m.end():])))}


def faithfulness_guard(source: str, output: str) -> dict[str, Any]:
    source = _presubstitute(source)
    output = _presubstitute(output)
    stated = _source_numbers(source)
    source_versions = {m.group().casefold() for m in VERSION_RE.finditer(source)}
    source_dates = {word.casefold() for word in _date_words(source)} | {MONTHS[month - 1] for month in stated.months}
    source_words = {token.casefold() for token in WORD_RE.findall(source)}
    source_words |= {POSSESSIVE_RE.sub("", word) for word in source_words} | source_dates
    numbers = sorted({m.group() for m in NUMBER_RE.finditer(output) if not _number_supported(output, m, stated)})
    dates = {word for word in _date_words(output) if word.casefold() not in source_dates}
    versions = sorted({m.group() for m in VERSION_RE.finditer(output) if m.group().casefold() not in source_versions})
    names = sorted(_unsupported_names(output, source_words) - {"May", "may"})
    numbers_dates = sorted(set(numbers) | dates)
    flags = sorted(set(numbers_dates + versions + names))
    return {"unsupported_numbers_dates": numbers_dates, "unsupported_versions": versions,
            "unsupported_names": names, "hallucination_flags": flags, "hallucination_flag_count": len(flags)}


def string_fields(value: Any, path: str = "$") -> Iterator[tuple[str, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, list):
        for index, entry in enumerate(value):
            yield from string_fields(entry, f"{path}[{index}]")
    elif isinstance(value, dict):
        for key, entry in value.items():
            yield from string_fields(entry, f"{path}.{key}")


# ---- Grounding of extracted string fields ----------------------------------------------------------------
# A field is ungrounded when it states something the source does not support: a number, date word, version,
# identifier or name the source lacks, or wording with no tie to the source at all. Restating the source in
# other forms of its own words is grounded: an inflection or derivation ("merged" for "merge", "failures" for
# "fail"), a clipped or expanded term ("oscilloscope" for "scope", "pull request" for "PR"), a joined compound,
# a value worked out from stated ones (a difference, a percentage change, a unit conversion), a date worked out
# from "tomorrow". A field that mixes source words with words of its own ("BigQuery cost" for "BigQuery bill",
# or an invented "improved reliability of the export") is reported as reworded, not as ungrounded: no lexical
# rule can tell a synonym from an invention there.

# Joining, framing and ordering words that state nothing on their own, beyond STOPWORDS.
GROUNDING_FUNCTION_WORDS: Final = STOPWORDS | frozenset("""
above after ago ahead already although among apart around away back because before behind below beside between
beyond despite down during earlier either else etc except including inside instead later near neither nor off once
outside past per plus rather since soon still though throughout together toward towards twice unless until upon
versus via vs whether while within without yet pm
self myself yourself himself herself itself ourselves themselves
first second third fourth fifth sixth seventh eighth ninth tenth
""".split())
WEEKDAYS: Final = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
WEEKDAY_ABBREVIATIONS: Final = {"mon": "monday", "tue": "tuesday", "tues": "tuesday", "wed": "wednesday", "thu": "thursday",
                                "thur": "thursday", "thurs": "thursday", "fri": "friday", "sat": "saturday", "sun": "sunday"}
# Two source numbers this close (in canonical tokens) belong to one statement ("from 80 seconds to 60 seconds"),
# so their sum, difference and ratio are values the source implies.
DERIVATION_WINDOW: Final = 6
# Irregular forms and the base word whose family they belong to.
_IRREGULAR_FORMS: Final = {form: base for base, *forms in (group.split() for group in """
tell told; say said; run ran rerun reran; write wrote written rewrote rewritten; build built rebuilt;
find found; do did done; redo redid redone; undo undid undone; go went gone; get got gotten; make made;
take took taken; give gave given; see saw seen; know knew known; come came; send sent; spend spent;
keep kept; leave left; lose lost; meet met; pay paid; sell sold; buy bought; bring brought;
think thought; teach taught; catch caught; hold held; feel felt; choose chose chosen; break broke broken;
draw drew drawn; grow grew grown; fall fell fallen; lead led; show shown; prove proven; speak spoke spoken;
begin began begun; hear heard; mean meant; understand understood; stand stood; win won; sit sat;
eat ate eaten; drive drove driven; ride rode ridden; rise rose risen; throw threw thrown; fly flew flown;
forget forgot forgotten; hide hid hidden; freeze froze frozen; wear wore worn; sleep slept; lay laid;
lend lent; deal dealt; dig dug; hang hung; stick stuck; strike struck; shoot shot; seek sought;
fight fought; use used using uses; explain explanation explanations; fail failure failures;
person people; man men; woman women; child children; analysis analyses; leaf leaves; half halves;
life lives; shelf shelves; knife knives
""".split(";")) for form in forms}
# Clipped or colloquial words and their full forms; either stands for the other.
_CLIPPINGS: Final = dict(pair.split(":") for pair in """
repro:reproduction prod:production repo:repository spec:specification config:configuration demo:demonstration
info:information auth:authentication init:initialization sync:synchronization exam:examination math:mathematics
stats:statistics param:parameter dev:development doc:document docs:documentation app:application sim:simulation
lab:laboratory temp:temperature env:environment perf:performance dedup:deduplication scope:oscilloscope
cap:capacitor db:database max:maximum avg:average approx:approximately admin:administrator ops:operations
lib:library msg:message prof:professor dept:department mgr:manager ref:reference calc:calculation
eval:evaluation impl:implementation func:function arg:argument var:variable num:number qty:quantity
photo:photograph phone:telephone fridge:refrigerator gym:gymnasium vet:veterinarian convo:conversation
intro:introduction physio:physiotherapy meds:medication appt:appointment dad:father mom:mother mum:mother
grandma:grandmother grandpa:grandfather
""".split())
# Suffix and the shortest stem it may leave, longest suffixes first.
_SUFFIXES: Final = (("ibility", 4), ("ability", 4), ("ment", 4), ("ness", 4), ("ence", 4), ("ance", 4), ("ency", 4),
                    ("ancy", 4), ("able", 4), ("ible", 4), ("ion", 4), ("ity", 4), ("ive", 4), ("ent", 4), ("ing", 3),
                    ("ed", 3), ("es", 3), ("er", 4), ("or", 4), ("al", 4), ("ly", 4), ("s", 3), ("e", 3))
# Prefixes that negate a word; the rest of the word must be at least this long to count as its base. Lexical
# grounding does not judge polarity either way ("tested" and "not tested" share every content word). Prefixes that
# often start unrelated words stay out ("re": "remember" is not "member"; "im": "improved" is not "proved").
_PREFIXES: Final = ("un", "in", "non")
_PREFIX_BASE_LENGTH: Final = 5
# One word that begins with another is a form of it when the shorter has at least this many letters.
_SHARED_PREFIX_LENGTH: Final = 5
# Units of one quantity and their size in its base unit, for recognising a converted value ("48 hours" as "2 days").
_UNIT_SCALES: Final[dict[str, tuple[str, float]]] = {
    "μs": ("time", 1e-6), "ms": ("time", 1e-3), "s": ("time", 1), "min": ("time", 60), "h": ("time", 3600),
    "day": ("time", 86400), "week": ("time", 604800),
    "hz": ("frequency", 1), "khz": ("frequency", 1e3), "mhz": ("frequency", 1e6),
    "mm": ("length", 1e-3), "cm": ("length", 1e-2), "m": ("length", 1), "km": ("length", 1e3),
    "mg": ("mass", 1e-3), "g": ("mass", 1), "kg": ("mass", 1e3), "ml": ("volume", 1e-3), "l": ("volume", 1),
    "mv": ("voltage", 1e-3), "v": ("voltage", 1), "μa": ("current", 1e-6), "ma": ("current", 1e-3), "a": ("current", 1),
    "mw": ("power", 1e-3), "w": ("power", 1), "ω": ("resistance", 1), "kω": ("resistance", 1e3),
    "pf": ("capacitance", 1e-12), "nf": ("capacitance", 1e-9), "μf": ("capacitance", 1e-6),
    "kb": ("data", 1e3), "mb": ("data", 1e6), "gb": ("data", 1e9), "tb": ("data", 1e12),
}
assert set(_UNIT_SCALES) <= CANONICAL_UNITS, "every convertible unit must be a canonical unit token"
RELATIVE_MARK_RE: Final = re.compile(r"\s*(?:%|percent\b|pct\b|x\b|×|times\b|fold\b)", re.IGNORECASE)
# The underscore is checked ahead: repeating a group that starts with one takes exponential time on a long run of underscores.
IDENTIFIER_RE: Final = re.compile(r"(?<![\w.-])(?=\w+_\w)\w+(?![\w-])")
ORDINAL_DAY_RE: Final = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\b", re.IGNORECASE)
FIELD_WORD_RE: Final = re.compile(r"[^\W\d_]+")
ACRONYM_RE: Final = re.compile(r"\b[A-Z]{2,6}\b")
NO_QUANTITY_WORDS: Final = frozenset({"no", "none", "nothing", "never", "without"})
# A derived number reads as a sum or difference only beside one of these words.
AGGREGATE_CUE_WORDS: Final = frozenset({"more", "fewer", "less", "down", "up", "cut", "cuts", "off", "gained", "lost", "saved"})
PART_OF_WHOLE_RE: Final = re.compile(r"\s+of\s+(?:the\s+|all\s+)?\d")
PART_OF_WHOLE_CUE: Final = "of-whole"
AGGREGATE_CUE_PREFIXES: Final = ("total", "combin", "increas", "decreas", "save", "saving", "differ", "reduc")
DERIVATION_CONTEXT_WORDS: Final = 5
NEGATION_REACH: Final = 2  # words after "no" that "no" still negates ("no duplicate rows")


def _stem(word: str) -> str:
    """A conflation key shared by the inflections and common derivations of one word ("merged", "merging" and
    "merge" all give "merg"). It is not a linguistic stem and is only ever compared with other keys."""
    word = _IRREGULAR_FORMS.get(word, word)
    stripped = True
    while stripped:
        stripped = False
        for suffix, shortest in _SUFFIXES:
            if not word.endswith(suffix) or len(word) - len(suffix) < shortest:
                continue
            if suffix == "s" and word[-2] in "sui" or suffix == "ed" and word[-3] == "e":
                continue  # "pass", "status", "analysis", "speed"
            if suffix == "es" and not word.endswith(("ses", "xes", "zes", "ches", "shes", "ies")):
                continue  # "failures" loses its "s" only
            word, stripped = word[: -len(suffix)], True
            break
    if word.endswith("ificat"):
        word = word[:-3]  # "verification" ~ "verify"
    if len(word) > 3 and word[-1] == word[-2] and word[-1] not in "aeioulsz":
        word = word[:-1]  # "stopp" ~ "stop"
    return word[:-1] + "i" if len(word) > 3 and word[-1] == "y" else word  # "study" ~ "studies"


def _family_keys(word: str) -> frozenset[str]:
    """Keys under which a word may meet a relative: its stem, the stem of its full or clipped form, and the stem
    of its base when it carries a negating prefix ("untested" ~ "tested")."""
    forms = {word, _CLIPPINGS.get(word, word)}
    forms |= {form[len(prefix):] for form in tuple(forms) for prefix in _PREFIXES
              if form.startswith(prefix) and len(form) - len(prefix) >= _PREFIX_BASE_LENGTH}
    stems = {_stem(form) for form in forms}
    return frozenset(stems | {_stem(clip) for clip, full in _CLIPPINGS.items() if _stem(full) in stems})


def _close_stems(first: str, second: str) -> bool:
    """Stems of one word family that end differently ("resolv" and "resolut", "connect" and "connectiv")."""
    shared = 0
    for a, b in zip(first, second):
        if a != b:
            break
        shared += 1
    rest = (len(first) - shared, len(second) - shared)
    return shared >= 5 and max(rest) <= 2 and sum(rest) <= 3


def _quantities(tokens: tuple[str, ...]) -> list[tuple[str, str]]:
    """(number, unit) for each plain number directly followed by a convertible unit, as canonical tokens."""
    return [(number, unit) for number, unit in zip(tokens, tokens[1:])
            if PLAIN_NUMBER_RE.fullmatch(number) and unit in _UNIT_SCALES]


def _tolerance(shown: str) -> float:
    """Half a unit of the last digit shown: "1.3" stands for anything from 1.25 to 1.35."""
    return 0.5 * 10 ** -len(shown.partition(".")[2]) + 1e-9


@dataclass(frozen=True)
class _GroundingSource:
    """What a source supports, computed once per item.

    text: the source with number forms rewritten, casefolded. words: its words as written, casefolded. tokens: its
    canonical tokens. stems: family keys of its words. acronyms: its all-capital words. initialisms: the initials
    of each run of three to five of its words. sums_differences: the sum and the difference of every two numbers
    stated within DERIVATION_WINDOW tokens of each other. relative: their percentage change, percentage share and
    ratio, which support an output number only when it is marked as relative ("12%", "3x"). quantities: its
    numbers with a convertible unit, as (dimension, size in the base unit). dates: its weekday and month words.
    versions: its version strings. shifted_weekdays and shifted_days: the weekdays and days of the month one day
    from its own, when it says tomorrow or yesterday.
    """
    text: str
    words: frozenset[str]
    tokens: frozenset[str]
    stems: frozenset[str]
    acronyms: frozenset[str]
    initialisms: frozenset[str]
    numbers: _SourceNumbers
    ordered: tuple[str, ...]
    sums_differences: frozenset[float]
    relative: frozenset[float]
    quantities: frozenset[tuple[str, float]]
    dates: frozenset[str]
    versions: frozenset[str]
    shifted_weekdays: frozenset[str]
    shifted_days: frozenset[str]

    def supports(self, word: str) -> bool:
        """True when the source has the word, another spelling of it, a relative of it, its two halves, or a
        word that begins with it or that it begins with."""
        unit = UNIT_ALIASES.get(word, "")
        if word in self.words or word in self.tokens or unit in self.tokens:
            return True
        if unit in _UNIT_SCALES and any(kind == _UNIT_SCALES[unit][0] for kind, _ in self.quantities):
            return True  # the unit of a converted quantity ("minute" where the source counts seconds)
        if MONTH_ABBREVIATIONS.get(word, "") in self.tokens or WEEKDAY_ABBREVIATIONS.get(word, "") in self.dates | self.shifted_weekdays:
            return True
        keys = _family_keys(word)
        if keys & self.stems or any(_close_stems(key, stem) for key in keys for stem in self.stems):
            return True
        if any(word[:cut] in self.words and word[cut:] in self.words for cut in range(3, len(word) - 2)):
            return True
        # A shortened or lengthened form of a source word ("Postgres" for "PostgreSQL", "checklist" for "check").
        return any(min(len(word), len(other)) >= _SHARED_PREFIX_LENGTH and (word.startswith(other) or other.startswith(word))
                   for other in self.words - GROUNDING_FUNCTION_WORDS)

    def negates(self, nouns: Sequence[str]) -> bool:
        """True when the source negates one of the nouns ("no duplicates", "without retries")."""
        wanted = {key for noun in nouns for key in _family_keys(noun)}
        return any(word in NO_QUANTITY_WORDS and wanted & {key for later in self.ordered[index + 1: index + 1 + NEGATION_REACH]
                                                           for key in _family_keys(later)}
                   for index, word in enumerate(self.ordered))

    def derives(self, core: str, *, relative_mark: bool, nearby: Sequence[str] = (), nouns: Sequence[str] = ()) -> bool:
        """True when a number absent from the source follows from two of its numbers, to the precision shown.

        A sum or difference counts only beside a comparative or aggregate cue among `nearby`, the words around the
        number ("from 4 to 7", "total", "combined", "more", "saved"). "0" counts only when the source negates one
        of `nouns` ("zero duplicates" for "no duplicates").
        """
        if not PLAIN_NUMBER_RE.fullmatch(core):
            return False
        if core == "0":
            return self.negates(nouns)
        cues = {word.casefold() for word in nearby}
        cued = bool((AGGREGATE_CUE_WORDS | {PART_OF_WHOLE_CUE}) & cues) or {"from", "to"} <= cues or any(word.startswith(AGGREGATE_CUE_PREFIXES) for word in cues)
        candidates = (self.sums_differences if cued else frozenset()) | (self.relative if relative_mark else frozenset())
        return any(abs(candidate - float(core)) <= _tolerance(core) for candidate in candidates)

    def converts(self, number: str, unit: str) -> bool:
        """True when the quantity is a source quantity in another unit ("2 days" for "48 hours")."""
        dimension, scale = _UNIT_SCALES[unit]
        return any(abs(size / scale - float(number)) <= _tolerance(number) for kind, size in self.quantities if kind == dimension)


def _plain_text(text: str) -> str:
    """Text with contractions and possessives folded as canonical_tokens folds them, case kept."""
    text = unicodedata.normalize("NFKC", text)
    return APOSTROPHE_RE.sub("", POSSESSIVE_S_RE.sub("", NOT_CONTRACTION_RE.sub(" not", text)))


def _grounding_source(source: str) -> _GroundingSource:
    presubstituted = _presubstitute(source)
    numbers = _source_numbers(presubstituted)
    plain_source = _plain_text(source)
    ordered = [match.group().casefold() for match in FIELD_WORD_RE.finditer(plain_source)]
    words = frozenset(ordered)
    tokens = canonical_tokens(source)
    dates = frozenset({word.casefold() for word in _date_words(presubstituted)} | {MONTHS[month - 1] for month in numbers.months})
    shifts = [shift for cue, shift in (("tomorrow", 1), ("yesterday", -1)) if cue in words]
    sums_differences: set[float] = set()
    relative: set[float] = set()
    stated = [(index, float(token)) for index, token in enumerate(tokens) if PLAIN_NUMBER_RE.fullmatch(token)]
    for position, (index, first) in enumerate(stated):
        for other, second in stated[position + 1:]:
            if other - index > DERIVATION_WINDOW:
                break
            low, high = sorted((first, second))
            sums_differences |= {high - low, high + low}
            relative |= {100 * (high - low) / base for base in (low, high) if base}
            relative |= {high / low, 100 * low / high} if low else set()
    return _GroundingSource(
        text=presubstituted.casefold(), words=words, tokens=frozenset(tokens),
        # A short function word is no relative of a content word ("not" and "noted").
        stems=frozenset(key for word in words for key in _family_keys(word)
                        if word not in GROUNDING_FUNCTION_WORDS or len(key) >= 4),
        acronyms=frozenset(match.group().casefold() for match in ACRONYM_RE.finditer(plain_source)),
        initialisms=frozenset("".join(word[0] for word in ordered[start: start + size])
                              for size in (3, 4, 5) for start in range(len(ordered) - size + 1)),
        numbers=numbers, ordered=tuple(ordered), sums_differences=frozenset(sums_differences), relative=frozenset(relative),
        quantities=frozenset((_UNIT_SCALES[unit][0], float(number) * _UNIT_SCALES[unit][1]) for number, unit in _quantities(tokens)),
        dates=dates, versions=frozenset(match.group().casefold() for match in VERSION_RE.finditer(presubstituted)),
        shifted_weekdays=frozenset(WEEKDAYS[(WEEKDAYS.index(day) + shift) % 7] for day in dates & set(WEEKDAYS) for shift in shifts),
        shifted_days=frozenset(str(int(match.group(1)) + shift) for match in ORDINAL_DAY_RE.finditer(presubstituted) for shift in shifts))


def _words_around(text: str, start: int, end: int) -> dict[str, list[str]]:
    """The words within DERIVATION_CONTEXT_WORDS of the span: all of them as `nearby`, the content words
    next to the span as `nouns` (the ones a "0" would count)."""
    before = FIELD_WORD_RE.findall(text[:start])[-DERIVATION_CONTEXT_WORDS:]
    after = FIELD_WORD_RE.findall(text[end:])[:DERIVATION_CONTEXT_WORDS]
    nouns = [word.casefold() for word in (*before[-2:], *after[:2]) if word.casefold() not in GROUNDING_FUNCTION_WORDS]
    nearby = [*before, *after]
    if PART_OF_WHOLE_RE.match(text, end):
        nearby.append(PART_OF_WHOLE_CUE)  # "7 of the 12 runs": the difference of the whole and a part
    return {"nearby": nearby, "nouns": nouns}


def _field_words(text: str) -> dict[str, list[str]]:
    """Every word of the field as `nearby`, its content words as `nouns`, for a number written as a word."""
    words = FIELD_WORD_RE.findall(text)
    return {"nearby": words, "nouns": [word.casefold() for word in words if word.casefold() not in GROUNDING_FUNCTION_WORDS]}


def _unsupported_specifics(field: str, source: _GroundingSource) -> list[tuple[str, str]]:
    """(kind, text) for each number, date word, version and identifier in a field that the source does not support."""
    text = _presubstitute(field)
    tokens = canonical_tokens(field)
    converted = {number for number, unit in _quantities(tokens) if source.converts(number, unit)}
    found: list[tuple[str, str]] = []
    for match in NUMBER_RE.finditer(text):
        core = _number_core(match.group())
        relative_mark = match.group().endswith("%") or RELATIVE_MARK_RE.match(text, match.end()) is not None
        dated = bool(DATE_BEFORE_RE.search(text[: match.start()]) or DATE_AFTER_RE.match(text[match.end():])
                     or ORDINAL_DAY_RE.match(text, match.start()))
        around = _words_around(text, match.start(), match.end())
        if not (_number_supported(text, match, source.numbers) or core in converted
                or source.derives(core, relative_mark=relative_mark, **around) or core in source.shifted_days and dated):
            found.append(("number", match.group()))
    digits = {_plain_number(number) for number in re.findall(r"\d+(?:\.\d+)?", text)}
    for token in tokens:
        # A number written as a word ("seven"); "one" is as often a pronoun as a count.
        written_as_word = token[-1].isdigit() and token.lstrip("-") not in digits and token != "1"
        if written_as_word and token not in source.numbers.values and token not in converted \
                and not source.derives(token, relative_mark=False, **_field_words(text)):
            found.append(("number", token))
    found += [("date", word) for word in sorted(_date_words(text))
              if word.casefold() not in source.dates | source.shifted_weekdays]
    found += [("version", match.group()) for match in VERSION_RE.finditer(text) if match.group().casefold() not in source.versions]
    found += [("identifier", match.group()) for match in IDENTIFIER_RE.finditer(text)
              if re.search(rf"(?<![\w-]){re.escape(match.group().casefold())}(?![\w-])", source.text) is None]
    return list(dict.fromkeys(found))


def field_grounding(field: str, source: _GroundingSource) -> dict[str, Any]:
    """How one extracted string stands against the source.

    unsupported: its numbers, date words, versions, identifiers and names that the source lacks. novel_terms: its
    other content words with no relative in the source. ungrounded: it has an unsupported specific, or none of its
    content words has a relative in the source.
    """
    specifics = _unsupported_specifics(field, source)
    text = _plain_text(field)
    matches = list(FIELD_WORD_RE.finditer(text))
    words = [match.group().casefold() for match in matches]
    judged: dict[int, bool] = {}
    for index, (match, word) in enumerate(zip(matches, words)):
        glued = match.start() > 0 and text[match.start() - 1].isdigit()
        if glued and (len(word) <= 2 or word in UNIT_ALIASES):
            continue  # an ordinal ending, unit or multiplier written against its number ("21st", "250mL", "10k")
        if word in GROUNDING_FUNCTION_WORDS or word in NUMBER_WORDS or word in WEEKDAYS or word in MONTHS:
            continue  # numbers and date words are judged as specifics
        raw = match.group()
        initialism = raw.isupper() and len(raw) >= 3 and word in source.initialisms  # "DLQ" for "dead letter queue"
        neighbours = (words[index - 1] + word if index else "", word + words[index + 1] if index + 1 < len(words) else "")
        joined = any(pair in source.words for pair in neighbours)  # "run time" for "runtime"
        judged[index] = initialism or joined or source.supports(word)
    # Consecutive content words that spell out a source acronym ("pull request" for "PR").
    for size in (2, 3, 4, 5):
        for start in range(len(words) - size + 1):
            run = range(start, start + size)
            if all(index in judged for index in run) and "".join(words[index][0] for index in run) in source.acronyms:
                judged.update(dict.fromkeys(run, True))
    novel: list[str] = []
    for index, supported in judged.items():
        if supported:
            continue
        match, raw = matches[index], matches[index].group()
        starts_sentence = SENTENCE_START_RE.search(text[: match.start()]) is not None
        # A capital that sentence case does not explain marks a name; a leading capital alone does not
        # ("Maintain the routine").
        if raw.isupper() and len(raw) >= 2 or any(c.isupper() for c in raw[1:]) or raw[0].isupper() and not starts_sentence:
            specifics.append(("name", raw))
        else:
            novel.append(words[index])
    foreign = bool(judged) and not any(judged.values())
    assert not foreign or specifics or novel, "a field with no supported content word has a novel word or an unsupported name"
    return {"unsupported": [{"kind": kind, "text": shown} for kind, shown in dict.fromkeys(specifics)],
            "novel_terms": sorted(set(novel)), "ungrounded": bool(specifics) or foreign}


def json_checks(output: str, schema: Mapping[str, Any], source: str | None = None) -> dict[str, Any]:
    def reject_constant(_value: str) -> Never:
        raise ValueError("Non-finite constants are not valid JSON")

    try:
        value = json.loads(output, parse_constant=reject_constant)
    except (ValueError, RecursionError):
        return {"json_parses": False, "schema_valid": False, "schema_errors": ["Output is not valid JSON"],
                "ungrounded_fields": [], "ungrounded_field_count": None, "all_strings_grounded": None,
                "reworded_fields": [], "reworded_field_count": None}
    errors = sorted(Draft202012Validator(schema).iter_errors(value), key=lambda e: str(list(e.path)))
    # Report paths and constraint names, avoiding giant dumps of an invalid response.
    details = [f"{'.'.join(map(str, e.path)) or '$'}: {e.validator}" for e in errors]
    ungrounded: list[dict[str, Any]] = []
    reworded: list[dict[str, Any]] = []
    if source is not None:
        support = _grounding_source(source)
        for path, field in string_fields(value):
            grounding = field_grounding(field, support)
            if grounding["ungrounded"]:
                ungrounded.append({"path": path, "unsupported": grounding["unsupported"], "novel_terms": grounding["novel_terms"]})
            elif grounding["novel_terms"]:
                reworded.append({"path": path, "novel_terms": grounding["novel_terms"]})
    return {"json_parses": True, "schema_valid": not errors, "schema_errors": details,
            "ungrounded_fields": ungrounded,
            "ungrounded_field_count": len(ungrounded) if source is not None else None,
            "all_strings_grounded": not ungrounded if source is not None else None,
            "reworded_fields": reworded,
            "reworded_field_count": len(reworded) if source is not None else None}


def key_fact_metrics(key_facts: Sequence[str], output: str) -> dict[str, Any]:
    """Per-item recall plus the raw counts, so reports can pool facts across items."""
    tokens = canonical_tokens(output)
    missing = [fact for fact in key_facts if not fact_present(fact, tokens)]
    return {"missing_key_facts": missing, "key_facts_total": len(key_facts),
            "key_facts_found": len(key_facts) - len(missing),
            "key_fact_recall": 1 - len(missing) / len(key_facts) if key_facts else 1.0}


def superseded_mentions(values: Sequence[str], output: str) -> list[str]:
    """Values the speaker corrected away that the output still states (tight window: the phrase itself)."""
    tokens = canonical_tokens(output)
    return [value for value in values if phrase_present(canonical_tokens(value), tokens, slack=0)]


# An inferred value is matched by its content tokens within this many extra tokens ("3.60 dollars for each board").
INFERENCE_SLACK: Final = 2


def inferred_mentions(values: Sequence[str], output: str) -> list[str]:
    """Values the source invites but never states (a product, a percentage, an unstated role) that the output states."""
    tokens = canonical_tokens(output)
    return [value for value in values if phrase_present(_fact_tokens(value), tokens, slack=INFERENCE_SLACK)]


# A summary's section label ("Done:", "**Open:**", "## Notes") at the start of a line or of a sentence.
SECTION_LABEL_RE: Final = re.compile(
    r"(?:^|(?<=\n)|(?<=[.!?]\s))[ \t]*(?:[-*>#]+[ \t]*)?(?:\*\*|__)?(done|open|notes)(?:\*\*|__)?[ \t]*(?::|(?=[ \t]*(?:\n|$)))(?:\*\*|__)?",
    re.IGNORECASE)
# In a summary without section labels, a sentence with one of these reports a plan or a gap, not a result.
PLAN_CUE_RE: Final = re.compile(
    r"\b(?:will|won't|plan(?:s|ned|ning)?|need(?:s|ed)?|going to|next|todo|to-do|still|pending|yet|tomorrow|upcoming|"
    r"scheduled|intends?|aims?|hopes?|wants?|should|must|due|open|unfinished|unresolved|unverified|untested|awaiting|waiting|"
    r"remains?|remaining|not|never|no|n't|cannot|failed|fails?)\b|n['\u2019]t\b", re.IGNORECASE)
SENTENCE_SPLIT_RE: Final = re.compile(r"(?<=[.!?;])\s+|\n+")


def summary_sections(summary: str) -> list[tuple[str, str]]:
    """The labeled sections of a summary in order, as (label, body) with the label in lower case.

    Text before the first label is the section "". A summary without labels is the one section "".
    """
    sections: list[tuple[str, str]] = []
    label, start = "", 0
    for match in SECTION_LABEL_RE.finditer(summary):
        body = summary[start: match.start()].strip()
        if body or label:
            sections.append((label, body))
        label, start = match.group(1).casefold(), match.end()
    body = summary[start:].strip()
    if body or label:
        sections.append((label, body))
    return sections


def status_claims(summary: str) -> list[str]:
    """The parts of a summary that report results: everything outside its "Open" sections.

    The summarize prompt puts planned, unfinished, failed and unverified work under "Open", so an unfinished item
    restated anywhere else is presented as done. A summary without section labels has no such structure; there, a
    sentence that carries a plan or negation cue is taken as reporting a gap.
    """
    sections = summary_sections(summary)
    if any(label for label, _ in sections):
        return [body for label, body in sections if label != "open" and body]
    return [sentence for sentence in SENTENCE_SPLIT_RE.split(summary) if sentence.strip() and not PLAN_CUE_RE.search(sentence)]


def extraction_claims(value: Any) -> list[str]:
    """The fields of an extraction that report results: its accomplishment descriptions."""
    if not isinstance(value, dict):
        return []
    section = value.get("accomplishments")
    return [row["description"] for row in section if isinstance(row, dict) and isinstance(row.get("description"), str)
            and row["description"].strip()] if isinstance(section, list) else []


def extraction_units(value: Any) -> list[str]:
    """One text per extracted item (an accomplishment with its metrics, a person with their role, a tag), so that a
    name and what the extraction ties to it sit in one unit."""
    if not isinstance(value, dict):
        return []
    units: list[str] = []
    for section in value.values():
        for row in section if isinstance(section, list) else [section]:
            text = ", ".join(field for _path, field in string_fields(row) if field.strip())
            if text:
                units.append(text)
    return units


# How many units before the one that names the thing may name its owner ("Priya Raman runs ops. She will write the plan.").
ATTRIBUTION_LOOKBACK: Final = 2


def attribution_metrics(attributions: Sequence[Any], units: Sequence[str], *, lookback: int = ATTRIBUTION_LOOKBACK) -> dict[str, Any]:
    """Whether the output ties each attributed thing to its own person or to one of the others.

    A unit is a sentence of a summary or one item of an extraction. A unit that states the thing (all its tokens in one
    window, as for a key fact) is right when it names the person, wrong when it names only one of the other people, and
    otherwise takes the nearest of the `lookback` units before it that names any of them. Names are compared by the
    tokens the person does not share with the others, so "Chris Tan" and "Chris Lee" differ by surname. An attribution is
    correct when one unit is right, misattributed when none is right and one is wrong, and missing otherwise. Lexical:
    a unit that names both people is taken as right, and a pronoun reaches back only `lookback` units.
    """
    tokenized = [canonical_tokens(unit) for unit in units]
    correct = 0
    wrong: list[str] = []
    for attribution in attributions:
        # A joining word inside a name ("Harlan and Daughters") names nobody.
        rivals = {token for name in attribution.others for token in canonical_tokens(name)} - STOPWORDS
        own = set(canonical_tokens(attribution.who)) - STOPWORDS - rivals
        rivals -= set(canonical_tokens(attribution.who))
        verdicts: set[bool] = set()
        for index, unit in enumerate(tokenized):
            if not fact_present(attribution.what, unit):
                continue
            for candidate in (unit, *reversed(tokenized[max(0, index - lookback): index])):
                named = set(candidate)
                if own & named or rivals & named:
                    verdicts.add(bool(own & named))
                    break
        if True in verdicts:
            correct += 1
        elif False in verdicts:
            wrong.append(f"{attribution.who}: {attribution.what}")
    return {"attributions_total": len(attributions), "attributions_correct": correct,
            "attribution_recall": correct / len(attributions) if attributions else None,
            "misattributions": wrong, "misattribution_count": len(wrong)}


def annotation_metrics(task: str, output: str, *, inferred_values: Sequence[str] = (), not_accomplished: Sequence[str] = (),
                       attributions: Sequence[Any] = ()) -> dict[str, Any]:
    """Diagnostics that need an item's own annotations: inferred values stated, unfinished work presented as done,
    and things tied to the wrong person. Each is reported only when the item carries the annotation.

    For an extraction that is not valid JSON the status and attribution checks are unknown (None), like its grounding.
    """
    result: dict[str, Any] = {}
    if inferred_values:
        mentions = inferred_mentions(inferred_values, output)
        result.update(inferred_value_mentions=mentions, inferred_value_mention_count=len(mentions))
    claims: list[str] | None
    units: list[str] | None
    if task == "extract":
        try:
            value = json.loads(output)
        except (ValueError, RecursionError):
            value = None
        claims, units = (extraction_claims(value), extraction_units(value)) if isinstance(value, dict) else (None, None)
    else:
        claims, units = status_claims(output), [unit for unit in SENTENCE_SPLIT_RE.split(output) if unit.strip()]
    if not_accomplished:
        leaked = leaked_phrases(not_accomplished, claims) if claims is not None else None
        result.update(unfinished_total=len(not_accomplished), unfinished_claimed=leaked,
                      unfinished_claimed_count=len(leaked) if leaked is not None else None)
    if attributions:
        result.update(attribution_metrics(attributions, units, lookback=0 if task == "extract" else ATTRIBUTION_LOOKBACK)
                      if units is not None else
                      {"attributions_total": len(attributions), "attributions_correct": None, "attribution_recall": None,
                       "misattributions": None, "misattribution_count": None})
    return result


def review_metrics(output: str, seeded_errors: Sequence[Any] | None) -> dict[str, Any]:
    """Schema checks for a review; with a seeded candidate, also which planted errors the claims name.

    seeded_errors is None for an ordinary candidate (no ground truth), empty for a clean control (every
    claim is a false alarm), and otherwise the planted errors, each detected when a claim of its own
    contains all tokens of any of its markers.
    """
    result = json_checks(output, REVIEW_SCHEMA)
    if not result["schema_valid"]:
        if seeded_errors is not None:
            result.update(seeded_errors_total=len(seeded_errors), seeded_errors_detected=0,
                          seeded_error_recall=0.0 if seeded_errors else None, missed_seeded_errors=[e.kind for e in seeded_errors],
                          clean_false_alarms=None, unmatched_claim_count=None)
        return result
    claims = [canonical_tokens(claim) for claim in json.loads(output)["unsupported_claims"]]
    result["unsupported_claim_count"] = len(claims)
    if seeded_errors is None:
        return result

    def names(claim: tuple[str, ...], error: Any) -> bool:
        return any(phrase_present(_fact_tokens(marker), claim, slack=len(claim)) for marker in error.markers)

    # One claim credits at most one planted error; errors with the fewest naming claims choose first.
    naming = {index: [c for c, claim in enumerate(claims) if names(claim, error)] for index, error in enumerate(seeded_errors)}
    credited: dict[int, int] = {}
    for index in sorted(naming, key=lambda i: len(naming[i])):
        free = [c for c in naming[index] if c not in credited.values()]
        if free:
            credited[index] = free[0]
    missed = [error for index, error in enumerate(seeded_errors) if index not in credited]
    unmatched = len(claims) - len(credited)
    result.update(seeded_errors_total=len(seeded_errors), seeded_errors_detected=len(seeded_errors) - len(missed),
                  seeded_error_recall=1 - len(missed) / len(seeded_errors) if seeded_errors else None,
                  missed_seeded_errors=[f"{error.kind}: {error.find} -> {error.replace}" for error in missed],
                  clean_false_alarms=None if seeded_errors else len(claims),
                  unmatched_claim_count=unmatched if seeded_errors else None)
    return result


def length_ratio(source: str, answer: str) -> float | None:
    """Words in the answer per word in the source; None for an empty source."""
    words = len(normalize(source).split())
    return len(normalize(answer).split()) / words if words else None


def llm_metrics(task: str, source: str, output: str, reference: str | None = None,
                key_facts: tuple[str, ...] = (), *, superseded_values: tuple[str, ...] = (),
                seeded_errors: Sequence[Any] | None = None, inferred_values: Sequence[str] = (),
                not_accomplished: Sequence[str] = (), attributions: Sequence[Any] = ()) -> dict[str, Any]:
    if task == "review":
        # A review lists claims about the candidate; recall and flag diagnostics do not apply to it.
        return review_metrics(output, seeded_errors)
    result = faithfulness_guard(source, output)
    if key_facts:
        result.update(key_fact_metrics(key_facts, output))
    if superseded_values:
        mentions = superseded_mentions(superseded_values, output)
        result.update(superseded_value_mentions=mentions, superseded_value_mention_count=len(mentions))
    match task:
        case "cleanup":
            terms = content_terms(source)
            preserved = terms & content_terms(output)
            recall = len(preserved) / len(terms) if terms else 1.0
            assert 0 <= recall <= 1
            result["content_preservation_recall"] = recall
            if reference is not None:
                result["reference_wer"] = stt_metrics(reference, output)["wer"]
        case "summarize":
            result["compression_ratio"] = length_ratio(source, output)
            result["sections_labeled"] = any(label for label, _ in summary_sections(output))
        case "extract":
            result.update(json_checks(output, extraction_schema(), source))
            if result["schema_valid"]:
                result["compression_ratio"] = length_ratio(source, " ".join(text for _, text in string_fields(json.loads(output))))
    if task in ("summarize", "extract"):
        result.update(annotation_metrics(task, output, inferred_values=inferred_values, not_accomplished=not_accomplished,
                                         attributions=attributions))
    return result


# Words that deny the action when they come before it, and status words that mark it unfinished anywhere.
DENIAL_TOKENS: Final = frozenset({"not", "no", "never", "without"})
UNFINISHED_TOKENS: Final = frozenset({"unconfirmed", "unresolved", "pending", "yet", "remain", "remained", "remaining",
                                      "proposed", "proposing", "planned", "scheduled", "future", "roadmap",
                                      "upcoming", "unverified", "awaiting", "awaited", "shadow", "until"})
UNFINISHED_PHRASES: Final = (("in", "progress"), ("no", "decision"))
# "No decision needed from leadership" says nothing is pending, so it does not mark the item unfinished.
NOTHING_PENDING: Final = frozenset({"needed", "required", "necessary"})
# A figure introduced by one of these is marked as superseded; the rest of its sentence does not restate
# the item ("fell to 3 hours (corrected from an initial figure of 9 hours)").
SUPERSEDED_MARKERS: Final = (("corrected", "from"), ("revised", "from"), ("superseded",), ("initial", "figure"),
                             ("initial", "estimate"), ("originally", "reported"), ("previously", "reported"))
# A multi-word capitalized name with a possessive ("Teodor Marsh's"), which credits the noun phrase it governs to
# that person. The phrase ends at the next clause boundary.
OTHER_OWNER_RE: Final = re.compile(r"\b(?:[A-Z][\w-]*\s+)+[A-Z][\w-]*['\u2019]s\b")
# A comma between digits is a thousands separator ("40,000"), not a clause break.
CLAUSE_BREAK_RE: Final = re.compile(r"(?<!\d),|,(?!\d)|;|\b(?:and|then)\b", re.IGNORECASE)
NOT_AN_OWNER: Final = frozenset(("january", "february", "march", "april", "may", "june", "july", "august", "september",
                                 "october", "november", "december", "monday", "tuesday", "wednesday", "thursday",
                                 "friday", "saturday", "sunday", "today", "yesterday", "tomorrow"))
LEAK_OVERLAP: Final = 0.6


# Verbs that report the same action, by family. A phrase's leading verb is matched by any member of its family,
# or by an inflection or derivation sharing its stem ("released" ~ "release", "migrated" ~ "migration").
ACTION_FAMILIES: Final = tuple(frozenset(family.split()) for family in (
    "ran run running runs completed complete completing finished finish finishing",
    "won win winning wins awarded award earned secured received receive got accepted offered extended",
    "shipped ship shipping released launched deployed delivered published rolled live",
    "built build building created developed implemented wrote",
    "cut reduced lowered trimmed shortened slashed dropped fell went",
    "improved improve increased raised boosted",
    "fixed resolved repaired patched",
    "reached hit achieved met attained",
    "verified validated confirmed",
    "tested load testing",
    "presented presenting gave spoke",
    "enabled activated",
    "migrated moved ported switched",
    "replaced swapped substituted",
    "submitted sent filed",
    "derived proved",
))
# The leading verb must sit this close (in content tokens) to the rest of the phrase's terms.
VERB_WINDOW: Final = 3


class _Claim(NamedTuple):
    """A claim sentence's canonical tokens, with the clause (split at , ; and then) each token belongs to."""
    tokens: tuple[str, ...]
    clauses: tuple[int, ...]


class _Anchors(NamedTuple):
    """Positions, among a claim's content tokens, of a phrase's verb and of its object terms."""
    body: tuple[int, ...]  # claim token index of each content token
    verbs: tuple[int, ...]
    objects: tuple[int, ...]


def _anchors(claim: _Claim, phrase: tuple[str, ...]) -> _Anchors | None:
    """Where the claim uses the phrase's leading verb (or a same-family verb) and its object terms.

    None when the phrase has no content token. A lead verb of four letters or fewer must match exactly or by
    family ("ran" is not "ranked" or "range"); a longer one also matches by stem.
    """
    content = [token for token in phrase if token not in STOPWORDS]
    if not content:
        return None
    lead = content[0]
    family = next((members for members in ACTION_FAMILIES if lead in members), frozenset({lead}))
    stem = lead[: max(3, len(lead) - 3)] if len(lead) > 4 else None
    body = tuple(index for index, token in enumerate(claim.tokens) if token not in STOPWORDS)
    verbs = tuple(i for i, index in enumerate(body)
                  if claim.tokens[index] in family or stem is not None and claim.tokens[index].startswith(stem))
    objects = tuple(i for i, index in enumerate(body) if claim.tokens[index] in content[1:] and claim.tokens[index] not in family)
    return _Anchors(body, verbs, objects)


def _acts_on_object(claim: _Claim, phrase: tuple[str, ...]) -> bool:
    """True when the claim uses the phrase's leading verb (or a same-family verb) next to the phrase's object.

    "Submitted the fellowship application" does not restate "won the fellowship", and "completed a 13 mile
    long run as the peak of the half marathon build" does not restate "ran the half marathon": the verb must
    be within VERB_WINDOW content tokens of an object term the claim shares.
    """
    anchors = _anchors(claim, phrase)
    if anchors is None:
        return True
    if not anchors.objects:
        return bool(anchors.verbs)
    return any(abs(verb - obj) <= VERB_WINDOW for verb in anchors.verbs for obj in anchors.objects)


def _status_marks(tokens: tuple[str, ...]) -> set[int]:
    """Indexes of the tokens that mark an item unfinished (pending, until, shadow, in progress, no decision, ...)."""
    marks = {index for index, token in enumerate(tokens) if token in UNFINISHED_TOKENS}
    for index in range(len(tokens) - 1):
        following = tokens[index + 2] if index + 2 < len(tokens) else None
        if (tokens[index], tokens[index + 1]) in UNFINISHED_PHRASES and following not in NOTHING_PENDING:
            marks.add(index + 1)
    return marks


def _qualified(claim: _Claim, phrase: tuple[str, ...]) -> bool:
    """True when the claim marks the phrase's action as unfinished.

    The status word must share a clause with the phrase's verb or an object term and sit within VERB_WINDOW
    content tokens of it: "a workaround until 2.5.0 was released" qualifies "released 2.5.0", while "shipped X
    to production, cutting checkout time until the holiday rush" and "shipped X after a two-week shadow
    rollout" qualify something else.
    """
    anchors = _anchors(claim, phrase)
    if anchors is None:
        return False
    position = {index: i for i, index in enumerate(anchors.body)}
    marks = [position[index] for index in _status_marks(claim.tokens) if index in position]
    return any(claim.clauses[anchors.body[mark]] == claim.clauses[anchors.body[anchor]] and abs(mark - anchor) <= VERB_WINDOW
               for mark in marks for anchor in (*anchors.verbs, *anchors.objects))


def _denied(claim: _Claim, phrase: tuple[str, ...], terms: set[str]) -> bool:
    """True when the claim reports the phrase's action as not done.

    A denial counts only before the action it denies: the phrase's verb when the claim uses it, else
    the last phrase term it uses. "Was not deployed to production" is denied; "launched offline mode with
    no downtime" is not. An unfinished-status word counts when it is bound to the phrase (see _qualified).
    """
    if _qualified(claim, phrase):
        return True
    sentence = claim.tokens
    verb = next((token for token in phrase if token in terms), None)
    positions = [index for index, token in enumerate(sentence) if token == verb] or \
                [index for index, token in enumerate(sentence) if token in terms][-1:]
    return bool(positions) and any(token in DENIAL_TOKENS for token in sentence[: positions[-1]])


def _without_other_owners(sentence: str) -> str:
    """The sentence minus each other person's name and the noun phrase their possessive governs.

    "After Mireille Dag's sign-off, shipped X" keeps "After , shipped X"; "Reviewed Teodor Marsh's detector PR
    and built Y" keeps "Reviewed  and built Y". A sentence-initial word is not part of the name when two
    capitalized words follow it.
    """
    kept: list[str] = []
    position = 0
    for match in OTHER_OWNER_RE.finditer(sentence):
        words = match.group().casefold().replace("\u2019", "'").removesuffix("'s").split()
        if match.start() < position or NOT_AN_OWNER & set(words):
            continue
        start = match.start()
        if not sentence[:start].strip() and len(words) > 2:
            start += len(match.group().split(None, 1)[0])
        kept.append(sentence[position:start])
        boundary = CLAUSE_BREAK_RE.search(sentence, match.end())
        position = boundary.start() if boundary else len(sentence)
    kept.append(sentence[position:])
    return "".join(kept)


def _claim_tokens(sentence: str) -> _Claim:
    """Tokens of a claim sentence that can credit the author with an item.

    What another named person's possessive governs ("Reviewed Teodor Marsh's detector PR") is that person's
    work, and what follows a superseded-figure marker is not the sentence's claim; both are dropped.
    """
    tokens: list[str] = []
    clauses: list[int] = []
    for clause, piece in enumerate(CLAUSE_BREAK_RE.split(_without_other_owners(sentence))):
        found = canonical_tokens(piece)
        tokens += found
        clauses += [clause] * len(found)
    cut = next((index for index in range(len(tokens)) for marker in SUPERSEDED_MARKERS
                if tuple(tokens[index: index + len(marker)]) == marker), len(tokens))
    return _Claim(tuple(tokens[:cut]), tuple(clauses[:cut]))


def leaked_phrases(phrases: Sequence[str], claims: Sequence[str]) -> list[str]:
    """Unfinished-work phrases that an affirmative claim sentence restates.

    A sentence restates a phrase when it shares at least LEAK_OVERLAP of the phrase's content tokens and
    states every quantity of the phrase with the same unit: "6 hours to 40 minutes" does not restate
    "4 hours to 40 minutes", and "Stop 2 mode ... mA" does not restate "2 mA". A sentence that denies the
    action ("was not deployed") reports the gap honestly and does not leak, as does one that marks the item pending,
    upcoming, unverified, awaited, in a shadow run or in progress, or that states a quantity only as a superseded
    figure, or that credits the work to another named person.
    """
    sentences = [_claim_tokens(sentence) for claim in claims for sentence in CLAIM_SPLIT_RE.split(claim) if sentence.strip()]
    leaked: list[str] = []
    for phrase in phrases:
        tokens = canonical_tokens(phrase)
        terms = set(tokens) - STOPWORDS
        anchors = _quantity_anchors(tokens)
        if terms and any(len(terms & set(sentence.tokens)) / len(terms) >= LEAK_OVERLAP
                         and all(_adjacent(anchor, sentence.tokens) for anchor in anchors)
                         and _acts_on_object(sentence, tokens)
                         and not _denied(sentence, tokens, terms)
                         for sentence in sentences):
            leaked.append(phrase)
    return leaked


def compile_metrics(output: str, item: Any, schema: Mapping[str, Any]) -> dict[str, Any]:
    source = item.source
    result = faithfulness_guard(source, output)
    checks = json_checks(output, schema)
    result.update(checks)
    result.update(key_fact_metrics(item.key_facts, output))
    result["not_accomplished_total"] = len(item.not_accomplished)
    result["not_accomplished"] = list(item.not_accomplished)
    try:
        value = json.loads(output)
    except ValueError:
        result.update(evidence_dates_valid=False, invalid_evidence_dates=[], not_accomplished_leaks=0, leaked_phrases=[])
        return result
    dates = {entry["date"] for entry in item.entries}
    cited = [date for section in ("resume_bullets", "star_stories", "technical_topics") for row in value.get(section, []) for date in row.get("evidence_dates", [])]
    invalid = sorted(set(cited) - dates)
    result["evidence_dates_valid"] = not invalid
    result["invalid_evidence_dates"] = invalid
    claims = [row.get("text", "") for row in value.get("resume_bullets", [])] + [row.get("result", "") for row in value.get("star_stories", [])]
    leaked = leaked_phrases(item.not_accomplished, claims)
    result.update(not_accomplished_leaks=len(leaked), leaked_phrases=leaked)
    # Competency labels and titles are generated categories, not factual claims about the source.
    label_free = {key: val for key, val in value.items()}
    for section in ("star_stories", "technical_topics"):
        label_free[section] = [{k: v for k, v in row.items() if k not in {"competencies", "title", "topic"}}
                               for row in value.get(section, []) if isinstance(row, dict)]
    result.update(faithfulness_guard(source, json.dumps(label_free, ensure_ascii=False)))
    return result


def score_output(task: str, item: Any, output: str) -> dict[str, Any]:
    """Every deterministic quality metric for one stored output; shared by live runs and offline re-scoring."""
    if task == "compile":
        return compile_metrics(output, item, compile_schema())
    return llm_metrics(task, item.raw_transcript, output, item.reference_cleaned, item.key_facts,
                       superseded_values=item.superseded_values, seeded_errors=item.seeded_errors,
                       inferred_values=item.inferred_values, not_accomplished=item.not_accomplished,
                       attributions=item.attributions)


def performance_metrics(generation: Generation, hourly_usd: float | None) -> dict[str, Any]:
    execution_s = generation.execution_time_ms / 1000 if generation.execution_time_ms is not None else None
    delay_s = generation.delay_time_ms / 1000 if generation.delay_time_ms is not None else None
    denominator = execution_s if execution_s is not None else generation.wall_time_s
    tokens_per_s = generation.completion_tokens / denominator if generation.completion_tokens is not None and denominator > 0 else None
    cost = (execution_s + delay_s) * hourly_usd / 3600 if execution_s is not None and delay_s is not None and hourly_usd is not None else None
    return {"wall_time_s": generation.wall_time_s, "delayTime": generation.delay_time_ms,
            "executionTime": generation.execution_time_ms, "worker_id": generation.worker_id,
            "job_id": generation.job_id, "prompt_tokens": generation.prompt_tokens,
            "completion_tokens": generation.completion_tokens, "tokens_per_s": tokens_per_s,
            "estimated_cost_usd": cost, "finish_reason": generation.finish_reason,
            "truncated": generation.finish_reason == "length",
            "reasoning_chars": generation.reasoning_chars, "reasoning_tokens": generation.reasoning_tokens,
            "decode_tokens_per_s": generation.decode_tokens_per_s,
            "prompt_tokens_per_s": generation.prompt_tokens_per_s, "first_token_s": generation.first_token_s,
            "chars_per_completion_token": len(generation.text) / generation.completion_tokens if generation.completion_tokens else None}
