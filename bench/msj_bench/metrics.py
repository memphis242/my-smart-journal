"""Deterministic lexical diagnostics, not a semantic truth oracle."""

from collections.abc import Iterator, Mapping, Sequence
import json
import re
import unicodedata
from typing import Any, Final, Never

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


METRICS_VERSION: Final = 2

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
    text = unicodedata.normalize("NFKC", text)
    text = THOUSANDS_SEP_RE.sub("", text)
    text = PLUS_WORD_RE.sub("", SIGN_WORD_RE.sub("-", text))
    return CLOCK_RE.sub(_clock_24h, CURRENCY_RE.sub(r"\1 $", text))


def canonical_tokens(text: str) -> tuple[str, ...]:
    """Tokens in which equivalent renderings of a quantity compare equal.

    "52 percent" == "52%", "minus 10 C" == "-10 °C", "3.3V" == "3.3 volts", "six" == "6", "$18.50" ==
    "18.50 dollars", "2026-11-18" == "18 November 2026", "2nd" == "2". Letters and digits are separate tokens.
    """
    text = APOSTROPHE_RE.sub("", POSSESSIVE_S_RE.sub("", _presubstitute(text).casefold()))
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


def phrase_present(phrase: tuple[str, ...], tokens: tuple[str, ...], *, slack: int = 3) -> bool:
    """True when every phrase token occurs, in any order, inside one window of len(phrase) + slack tokens."""
    wanted = set(phrase)
    if not wanted:
        return False
    width = len(phrase) + slack if len(wanted) > 1 else 1
    return any(wanted <= set(tokens[start: start + width]) for start in range(len(tokens)))


def _fact_tokens(fact: str) -> tuple[str, ...]:
    tokens = canonical_tokens(fact)
    content = tuple(token for token in tokens if token not in STOPWORDS)
    return content or tokens


def fact_present(fact: str, output_tokens: tuple[str, ...]) -> bool:
    return phrase_present(_fact_tokens(fact), output_tokens)


POSSESSIVE_RE: Final = re.compile(r"(?:'|\u2019)(?:s|ll|m|re|ve|d|t)$", re.IGNORECASE)
SENTENCE_START_RE: Final = re.compile(r"(?:(?:^|\n)\s*(?:[-*]|\d+\.)?\s*|[.!?:;]\s+|[\"\u201c\u2018\[(]\s*)$")
MARKDOWN_MARKUP_RE: Final = re.compile(r"\*\*|__|^[ \t]*#{1,6}[ \t]+", re.MULTILINE)
NUMERIC_PREFIX_RE: Final = re.compile(r"\d+(?:[.,:]\d+)*")
MONTH_CONTEXT_RE: Final = re.compile(r"(?:\d(?:st|nd|rd|th)?,?\s+|\b(?:in|of|since|until|by|from|during|last|next|this|early|late|mid)\s+)$",
                                     re.IGNORECASE)


def _unsupported_names(output: str, source_words: set[str]) -> set[str]:
    """Capitalized tokens absent from the source, ignoring possessives and ordinary sentence-initial words.

    A unit glued to its number ("1.5L"), a unit symbol for a spelled-out source unit ("V" for "volts"),
    and hyphen or slash compounds with a supported part ("Go-based") are not names.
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
        prefix = NUMERIC_PREFIX_RE.match(shown)
        token = shown[prefix.end():].lstrip(".-/") if prefix else shown
        if not token or not any(c.isupper() for c in token) or supported(token):
            continue
        parts = [part for part in re.split(r"[/-]", token) if part]
        if len(parts) > 1 and any(supported(part) for part in parts if any(c.isupper() for c in part)):
            continue
        sentence_initial = SENTENCE_START_RE.search(output[: match.start()]) is not None
        if sentence_initial and all(part[1:].islower() for part in parts):
            continue
        found.add(shown)
    return found


def _source_numbers(source: str) -> tuple[set[str], set[int]]:
    """Every numeric value the source states, plus the month numbers its dates imply."""
    numbers: set[str] = set()
    for match in NUMBER_RE.finditer(source):
        core = _number_core(match.group())
        numbers |= {core, core.lstrip("-"), *(_plain_number(part) for part in re.split(r"[-/]", core.lstrip("-")) if part)}
    tokens = canonical_tokens(source)
    numbers |= {token for token in tokens if token[-1].isdigit()} | {token.lstrip("-") for token in tokens if token[-1].isdigit()}
    # "may" as a token is usually the verb; the month counts only through _date_words or an ISO date.
    months = {MONTHS.index(token) + 1 for token in tokens if token in MONTHS and token != "may"}
    months |= {int(match.group(2)) for match in ISO_DATE_RE.finditer(source) if 1 <= int(match.group(2)) <= 12}
    months |= {5} if any(word == "May" for word in _date_words(source)) else set()
    return numbers, months


def _number_core(text: str) -> str:
    """A number without unit suffix or plus sign, in canonical spelling ("52%" -> "52", "+2" -> "2")."""
    return _plain_number(re.sub(r"(?:%|°[CFcf])$", "", text).lstrip("+"))


def _number_supported(text: str, numbers: set[str], months: set[int]) -> bool:
    core = _number_core(text)
    if core in numbers:
        return True
    iso = ISO_DATE_RE.fullmatch(core)
    if iso:
        return iso.group(1) in numbers and str(int(iso.group(3))) in numbers and (
            int(iso.group(2)) in months or str(int(iso.group(2))) in numbers)
    # A range or fraction ("5-10", "3/4") is supported by its parts; a clock time or version is not.
    parts = [part for part in re.split(r"[-/]", core.lstrip("-")) if part]
    return len(parts) > 1 and all(_plain_number(part) in numbers for part in parts)


def _date_words(text: str) -> set[str]:
    """Weekday and month words as written. "may" is usually the modal verb, so it counts as a month only
    when capitalized next to a day or year, or after a date preposition."""
    return {m.group() for m in DATE_WORD_RE.finditer(text)
            if m.group().casefold() != "may" or (m.group() == "May" and (
                MONTH_CONTEXT_RE.search(text[: m.start()]) or re.match(r",?\s+\d", text[m.end():])))}


def faithfulness_guard(source: str, output: str) -> dict[str, Any]:
    source = _presubstitute(source)
    output = _presubstitute(output)
    source_numbers, source_months = _source_numbers(source)
    source_versions = {m.group().casefold() for m in VERSION_RE.finditer(source)}
    source_dates = {word.casefold() for word in _date_words(source)} | {MONTHS[month - 1] for month in source_months}
    source_words = {token.casefold() for token in WORD_RE.findall(source)}
    source_words |= {POSSESSIVE_RE.sub("", word) for word in source_words} | source_dates
    numbers = sorted({m.group() for m in NUMBER_RE.finditer(output)
                      if not _number_supported(m.group(), source_numbers, source_months)})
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


def json_checks(output: str, schema: Mapping[str, Any], source: str | None = None) -> dict[str, Any]:
    def reject_constant(_value: str) -> Never:
        raise ValueError("Non-finite constants are not valid JSON")

    try:
        value = json.loads(output, parse_constant=reject_constant)
    except (ValueError, RecursionError):
        return {"json_parses": False, "schema_valid": False, "schema_errors": ["Output is not valid JSON"],
                "ungrounded_fields": [], "ungrounded_field_count": None, "all_strings_grounded": None}
    errors = sorted(Draft202012Validator(schema).iter_errors(value), key=lambda e: str(list(e.path)))
    # Report paths and constraint names, avoiding giant dumps of an invalid response.
    details = [f"{'.'.join(map(str, e.path)) or '$'}: {e.validator}" for e in errors]
    ungrounded: list[dict[str, Any]] = []
    if source is not None:
        terms = set(canonical_tokens(source))
        for path, field in string_fields(value):
            missing = sorted(set(canonical_tokens(field)) - terms - STOPWORDS)
            if missing:
                ungrounded.append({"path": path, "missing_terms": missing})
    return {"json_parses": True, "schema_valid": not errors, "schema_errors": details,
            "ungrounded_fields": ungrounded,
            "ungrounded_field_count": len(ungrounded) if source is not None else None,
            "all_strings_grounded": not ungrounded if source is not None else None}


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


def review_metrics(output: str, seeded_errors: Sequence[Any] | None) -> dict[str, Any]:
    """Schema checks for a review; with a seeded candidate, also which planted errors the claims name.

    seeded_errors is None for an ordinary candidate (no ground truth), empty for a clean control (every
    claim is a false alarm), and otherwise the planted errors, each detected when one claim contains all
    tokens of any of its markers.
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

    missed = [error for error in seeded_errors if not any(names(claim, error) for claim in claims)]
    unmatched = sum(1 for claim in claims if not any(names(claim, error) for error in seeded_errors))
    result.update(seeded_errors_total=len(seeded_errors), seeded_errors_detected=len(seeded_errors) - len(missed),
                  seeded_error_recall=1 - len(missed) / len(seeded_errors) if seeded_errors else None,
                  missed_seeded_errors=[f"{error.kind}: {error.find} -> {error.replace}" for error in missed],
                  clean_false_alarms=None if seeded_errors else len(claims),
                  unmatched_claim_count=unmatched if seeded_errors else None)
    return result


def llm_metrics(task: str, source: str, output: str, reference: str | None = None,
                key_facts: tuple[str, ...] = (), *, superseded_values: tuple[str, ...] = (),
                seeded_errors: Sequence[Any] | None = None) -> dict[str, Any]:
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
            source_length = len(normalize(source).split())
            result["compression_ratio"] = len(normalize(output).split()) / source_length if source_length else None
        case "extract":
            result.update(json_checks(output, extraction_schema(), source))
    return result


CLAIM_SPLIT_RE: Final = re.compile(r"(?<=[.!?;])\s+")
NEGATION_RE: Final = re.compile(r"\b(?:not|no|never|without|unconfirmed|unresolved|pending|remain(?:s|ed)?|yet)\b|n't\b", re.IGNORECASE)
LEAK_OVERLAP: Final = 0.6


def _quantity_anchors(tokens: tuple[str, ...]) -> list[tuple[str, ...]]:
    """Each number in a phrase with the unit or noun that follows it ("2 mA" -> ("2", "ma"))."""
    anchors: list[tuple[str, ...]] = []
    for index, token in enumerate(tokens):
        if token[-1].isdigit():
            following = tokens[index + 1] if index + 1 < len(tokens) else ""
            anchors.append((token, following) if following and following not in STOPWORDS and not following[-1].isdigit() else (token,))
    return anchors


def leaked_phrases(phrases: Sequence[str], claims: Sequence[str]) -> list[str]:
    """Unfinished-work phrases that an affirmative claim sentence restates.

    A sentence restates a phrase when it shares at least LEAK_OVERLAP of the phrase's content tokens and
    states every quantity of the phrase with the same unit: "6 hours to 40 minutes" does not restate
    "4 hours to 40 minutes", and "Stop 2 mode ... mA" does not restate "2 mA".
    """
    # A negated sentence ("was not deployed") reports the gap honestly, so only affirmative sentences can leak.
    sentences = [canonical_tokens(sentence) for claim in claims for sentence in CLAIM_SPLIT_RE.split(claim)
                 if sentence.strip() and not NEGATION_RE.search(sentence)]
    leaked: list[str] = []
    for phrase in phrases:
        tokens = canonical_tokens(phrase)
        terms = set(tokens) - STOPWORDS
        anchors = _quantity_anchors(tokens)
        if terms and any(len(terms & set(sentence)) / len(terms) >= LEAK_OVERLAP
                         and all(phrase_present(anchor, sentence, slack=0) and _adjacent(anchor, sentence) for anchor in anchors)
                         for sentence in sentences):
            leaked.append(phrase)
    return leaked


def _adjacent(anchor: tuple[str, ...], tokens: tuple[str, ...]) -> bool:
    return len(anchor) == 1 or any(tokens[i: i + 2] == anchor for i in range(len(tokens) - 1))


def compile_metrics(output: str, item: Any, schema: Mapping[str, Any]) -> dict[str, Any]:
    source = item.source
    result = faithfulness_guard(source, output)
    checks = json_checks(output, schema)
    result.update(checks)
    result.update(key_fact_metrics(item.key_facts, output))
    result["not_accomplished_total"] = len(item.not_accomplished)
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
                       superseded_values=item.superseded_values, seeded_errors=item.seeded_errors)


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
            "reasoning_chars": generation.reasoning_chars,
            "decode_tokens_per_s": generation.decode_tokens_per_s,
            "prompt_tokens_per_s": generation.prompt_tokens_per_s, "first_token_s": generation.first_token_s,
            "chars_per_completion_token": len(generation.text) / generation.completion_tokens if generation.completion_tokens else None}
