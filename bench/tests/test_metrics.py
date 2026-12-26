import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from msj_bench.backends import Generation
from msj_bench.metrics import faithfulness_guard, json_checks, llm_metrics, normalize, performance_metrics, stt_metrics
from msj_bench.tasks import extraction_schema, REVIEW_SCHEMA


def test_normalization_unicode_numbers_versions():
    assert normalize("Zoë, CAFÉ! v2 uses 3.5 V.") == "zoë café v2 uses 3.5 v"
    assert stt_metrics("Zoë, café; 3.5 V v2!", "ZOË café 3.5 v V2") == {"wer": 0, "cer": 0}
    assert stt_metrics("3.5", "35")["wer"] == 1
    assert stt_metrics("v2", "v3")["wer"] == 1


@pytest.mark.parametrize(("reference", "output", "expected"), [("", "", 0), ("one two", "", 1), ("", "new words", 2)])
def test_empty_transcripts(reference, output, expected):
    assert stt_metrics(reference, output)["wer"] == expected


def test_guard_exact_numbers_dates_names():
    source = "Zoë ran v2 at 3.5 V on Wednesday, 2026-11-18, with STM32."
    assert faithfulness_guard(source, source)["hallucination_flag_count"] == 0
    flags = faithfulness_guard(source, "Zoë ran v3 at 3.7 V on Thursday with Niko.")
    assert set(flags["hallucination_flags"]) == {"v3", "3.7", "Thursday", "Niko"}
    assert "2" in faithfulness_guard("12 trials", "2 trials")["unsupported_numbers_dates"]
    assert "2026-11-19" in faithfulness_guard(source, "2026-11-19")["unsupported_numbers_dates"]
    assert "thursday" in faithfulness_guard(source, "on thursday")["unsupported_numbers_dates"]
    assert faithfulness_guard("3.5 V", "３.５ V")["hallucination_flag_count"] == 0


def test_cleanup_realistic_and_reference():
    source = "Um, I, I measured the sensor at 3.5 V with Mira."
    cleaned = "I measured the sensor at 3.5 V with Mira."
    metrics = llm_metrics("cleanup", source, cleaned, cleaned, ("Mira", "3.5 V"))
    assert metrics["content_preservation_recall"] == 1
    assert metrics["reference_wer"] == 0
    assert metrics["key_fact_recall"] == 1
    empty = llm_metrics("cleanup", source, "", cleaned)
    assert empty["content_preservation_recall"] == 0
    assert empty["reference_wer"] == 1
    assert llm_metrics("cleanup", "um uh the", "")["content_preservation_recall"] == 1


def test_key_fact_number_words_and_currency_forms():
    metrics = llm_metrics("cleanup", "five sensors cost 18.50 dollars", "Five sensors cost $18.50.",
                          key_facts=("5 sensors", "18.50 dollars"))
    assert metrics["key_fact_recall"] == 1


def test_json_validation_and_nested_grounding(empty_extraction):
    value = {**empty_extraction,
             "projects": ["Lantern"],
             "accomplishments": [{"description": "Reduced latency", "metrics": ["20 ms"]}],
             "people_roles": [{"name": "Mira", "role": "engineer"}]}
    source = "Mira, the engineer on Lantern, reduced latency to 20 ms for a slow sensor."
    valid = llm_metrics("extract", source, json.dumps(value))
    assert valid["json_parses"] and valid["schema_valid"] and valid["all_strings_grounded"]
    value["people_roles"][0]["name"] = "Invented Person"
    invalid = llm_metrics("extract", source, json.dumps(value))
    assert invalid["schema_valid"] and not invalid["all_strings_grounded"]
    assert invalid["ungrounded_fields"][0]["path"] == "$.people_roles[0].name"
    assert not llm_metrics("extract", source, "{}")["schema_valid"]
    assert not llm_metrics("extract", source, "```json\n{}\n```")["json_parses"]
    assert not json_checks('NaN', extraction_schema())["json_parses"]


def test_summary_review_and_performance():
    assert llm_metrics("summarize", "one two three four", "one two")["compression_ratio"] == .5
    assert llm_metrics("summarize", "", "")["compression_ratio"] is None
    assert llm_metrics("review", "a source", '{"unsupported_claims": ["invented metric"]}')["unsupported_claim_count"] == 1
    result = performance_metrics(Generation("hi", "reported-model", 5, 20, 100, 2000, 3000, "worker"), .58)
    assert result["tokens_per_s"] == pytest.approx(100 / 3)
    assert result["estimated_cost_usd"] == pytest.approx(5 * .58 / 3600)
    assert performance_metrics(Generation("", None, 0), .58)["tokens_per_s"] is None
    assert performance_metrics(Generation("local", "cpu", 2, completion_tokens=10), None)["estimated_cost_usd"] is None


def test_guard_ignores_possessives_and_sentence_initial_words() -> None:
    from msj_bench.metrics import faithfulness_guard
    source = "Jules Reed and I opened ticket HBR-42."
    output = "Consequently, Jules's ticket HBR-42 is open and Morgan approved it. Taylor agreed."
    names = faithfulness_guard(source, output)["unsupported_names"]
    # Known limitation: a new name that only appears sentence-initially ("Taylor") is not flagged.
    assert names == ["Morgan"]


def test_guard_accepts_identifiers_the_source_prints() -> None:
    source = "Unit 1D signed a plan. 3C is complaining about noise from 4C, and 2B was sold."
    assert faithfulness_guard(source, "Unit 1D has a plan; 3C complains about 4C; 2B was sold.")["hallucination_flags"] == []
    assert faithfulness_guard(source, "Unit 1E has a plan.")["hallucination_flags"] == ["1E"]


def test_guard_number_formatting_and_words() -> None:
    from msj_bench.metrics import faithfulness_guard
    source = "At 115200 baud we saw 2 errors in 10000 bytes. Nineteen reconnects passed."
    output = "At 115,200 baud: 2 errors in 10,000 bytes; 19 reconnects passed, 21 total."
    assert faithfulness_guard(source, output)["unsupported_numbers_dates"] == ["21"]


def test_guard_ignores_json_field_initial_words_and_contractions() -> None:
    from msj_bench.metrics import faithfulness_guard
    source = "i will review the ring buffer and i am testing it"
    output = '{"actions": ["Reviewed ring buffer", "Testing it"], "note": "I’ll test; I’m done"}'
    assert faithfulness_guard(source, output)["unsupported_names"] == []


@pytest.mark.parametrize(("first", "second"), [
    ("52 percent", "52%"), ("minus 10 C", "-10 °C"), ("3.3V", "3.3 volts"), ("six partitions", "6 partitions"),
    ("$18.50", "18.5 dollars"), ("17 terabytes per day", "17 TB/day"), ("2026-11-18", "November 18th, 2026"),
    ("11:59 pm", "23:59"), ("twenty-five kilohertz", "25 kHz"), ("31 degrees Celsius", "31°C"),
    ("10,000 bytes", "10000 bytes"), ("Jules Reed's", "jules reed"), ("one hundred percent", "100%"), ("Nov 2", "2 November"),
])
def test_canonical_tokens_equate_renderings_of_one_quantity(first, second):
    from msj_bench.metrics import canonical_tokens
    assert sorted(canonical_tokens(first)) == sorted(canonical_tokens(second))


@pytest.mark.parametrize(("first", "second"), [("12 mm", "12 cm"), ("3.5", "35"), ("v2", "v3"), ("-10 C", "10 C"),
                                               ("2.5.0", "2.5"), ("14:30", "14:45"), ("6 hours", "4 hours")])
def test_canonical_tokens_keep_real_differences(first, second):
    from msj_bench.metrics import canonical_tokens
    assert canonical_tokens(first) != canonical_tokens(second)


def test_key_facts_match_reformatted_values_but_need_number_and_unit_together():
    from msj_bench.metrics import key_fact_metrics
    output = "Idle current fell 52% at -10 C; 6 partitions, rolloff -40 dB/decade. Review Wednesday at 2:30 pm with Mira Vale's team."
    facts = ("52 percent", "minus 10 C", "six partitions", "minus 40 dB per decade", "14:30", "Mira Vale")
    assert key_fact_metrics(facts, output)["missing_key_facts"] == []
    scattered = "We ran 2 trials. Much later the ADC sampled in kHz ranges, somewhere between one and many more of them."
    result = key_fact_metrics(("2 kHz", "ADC"), scattered)
    assert result["missing_key_facts"] == ["2 kHz"] and (result["key_facts_found"], result["key_facts_total"]) == (1, 2)


def test_guard_accepts_reformatting_and_still_flags_changed_values():
    source = ("Thermal chamber at minus 10 C, about 52 percent less, 1.5 L of water, plus 2% offset, due 2026-11-18. "
              "My dad's Go service ran at 3 volts and it may work; 17 terabytes per day.")
    same = ("At -10 C (52% less) with 1.5L and a +2% offset, due 18 November 2026 (Nov 18). Dad's Go-based service at 3 V may "
            "work. Status: Completed/Resolved. 17 TB per day.")
    assert faithfulness_guard(source, same)["hallucination_flags"] == []
    changed = faithfulness_guard(source, "At -12 C, 25% less with 1.5 L, due 2026-11-19 in May 2027 when Morgan ran it at 3 V.")
    assert set(changed["hallucination_flags"]) == {"-12", "25%", "2026-11-19", "2027", "May", "Morgan"}
    assert faithfulness_guard("It was 10 C outside.", "It was -10 C outside.")["hallucination_flags"] == ["-10"]


def test_superseded_values_and_review_have_no_recall_noise():
    summary = llm_metrics("summarize", "The review is Tuesday, no wait, Wednesday. Error was 12 mm, not 12 cm.",
                          "Review on Tuesday; error 12 mm.", key_facts=("Wednesday", "12 mm"), superseded_values=("Tuesday", "12 cm"))
    assert summary["superseded_value_mentions"] == ["Tuesday"] and summary["key_fact_recall"] == .5
    review = llm_metrics("review", "a source", '{"unsupported_claims": []}', key_facts=("Wednesday",))
    assert "key_fact_recall" not in review and "hallucination_flag_count" not in review


def test_review_with_seeded_errors_is_scored_against_them():
    from msj_bench.datasets import SeededError
    from msj_bench.metrics import review_metrics
    seeded = (SeededError("changed_number", "85 ms", "58 ms", ("58",)),
              SeededError("plan_as_done", "Nobody has deployed", "We deployed", ("deployed", "production")))
    found = review_metrics(json.dumps({"unsupported_claims": ["Median fell to 58 ms (source: 85 ms)", "Python was used"]}), seeded)
    assert (found["seeded_errors_detected"], found["seeded_error_recall"], found["unmatched_claim_count"]) == (1, .5, 1)
    assert found["missed_seeded_errors"] == ["plan_as_done: Nobody has deployed -> We deployed"] and found["clean_false_alarms"] is None
    clean = review_metrics(json.dumps({"unsupported_claims": ["one", "two"]}), ())
    assert clean["clean_false_alarms"] == 2 and clean["seeded_error_recall"] is None
    assert review_metrics("not json", seeded)["seeded_error_recall"] == 0
    assert "seeded_error_recall" not in review_metrics('{"unsupported_claims": []}', None)


def test_guard_ignores_markdown_emphasis_on_section_labels():
    source = "I fixed the bug with Niko."
    output = "**Done:** I fixed the bug with Niko.\n\n## Open\nNothing.\n\n__Notes:__ It was with Mira."
    assert set(faithfulness_guard(source, output)["hallucination_flags"]) == {"Mira"}


@pytest.mark.parametrize(("fact", "output"), [("12 mm", "12 cm error, 3 mm drift"), ("2 mA", "Stop 2 mode draws 5 mA"),
                                              ("3.3 V", "runs at 5 V on 3.3 rail"), ("did not merge", "I did merge it")])
def test_key_fact_number_needs_its_own_unit_and_negators_are_content(fact, output):
    from msj_bench.metrics import key_fact_metrics
    assert key_fact_metrics((fact,), output)["missing_key_facts"] == [fact]


def test_key_fact_unit_adjacency_keeps_reformatted_hits():
    from msj_bench.metrics import key_fact_metrics
    output = "Error 12mm, idle 2 milliamps, rail at 3.3 volts, p95 18 ms to 21 ms, 14 of the controls; did not merge."
    facts = ("12 mm", "2 mA", "3.3 V", "18 to 21 milliseconds", "14 controls", "did not merge")
    assert key_fact_metrics(facts, output)["missing_key_facts"] == []


@pytest.mark.parametrize(("source", "output", "flag"), [
    ("Chamber at minus 10 C.", "Chamber at 10 C.", "10"), ("Offset was -3 mV.", "Offset was 3 mV.", "3"),
    ("Report due 2026-11-18.", "We ran 18 trials on 11 boards.", "11,18"),
    ("We used 5 boards. Later 10 trials ran.", "It took 5-10 tries.", "5-10"),
    ("We met Acme today.", "A joint Acme/Initech demo.", "Initech"),
])
def test_guard_flags_dropped_signs_date_parts_as_counts_ranges_and_compound_parts(source, output, flag):
    assert faithfulness_guard(source, output)["hallucination_flags"] == flag.split(",")


def test_guard_still_supports_stated_forms():
    source = "Report due 2026-11-18. It took 5-10 tries, between 2 and 4 hours, at 10 C; the Go service met Acme."
    output = "Due 18 November 2026 (Nov 18, 18/11/2026, in 2026). 5-10 tries, 2-4 hours at 10 C. A Go-based Acme demo."
    assert faithfulness_guard(source, output)["hallucination_flags"] == []


def test_review_markers_are_specific_and_a_claim_credits_one_error():
    from msj_bench.datasets import load_dataset
    from msj_bench.metrics import canonical_tokens, review_metrics
    traps = {item.id: item for item in load_dataset("review-traps")}
    for item in traps.values():
        for error in item.seeded_errors or ():
            outside = canonical_tokens(item.reference_cleaned.replace(error.replace, " "))
            for marker in error.markers:
                tokens = canonical_tokens(marker)
                # A one-word marker must be a word the candidate uses only inside the planted error.
                assert len(tokens) > 1 or tokens[0] not in outside, (item.id, marker)
    seeded = traps["synth-02-seeded"].seeded_errors
    unrelated = review_metrics(json.dumps({"unsupported_claims": ["Python was not used in production"]}), seeded)
    assert unrelated["seeded_errors_detected"] == 0 and unrelated["unmatched_claim_count"] == 1
    both_in_one = review_metrics(json.dumps({"unsupported_claims": ["58 ms is wrong and the index was not deployed"]}), seeded)
    assert both_in_one["seeded_errors_detected"] == 1
    separate = review_metrics(json.dumps({"unsupported_claims": ["Median was 85 ms, not 58 ms", "Index was not deployed"]}), seeded)
    assert separate["seeded_errors_detected"] == 2 and separate["unmatched_claim_count"] == 0


def test_unicode_minus_sign_is_a_sign():
    from msj_bench.metrics import key_fact_metrics
    source = "Rolloff was about minus 34, expected minus 40 dB per decade."
    assert faithfulness_guard(source, "Measured \u221234 dB/decade vs expected \u221240 dB/decade.")["hallucination_flags"] == []
    assert key_fact_metrics(("minus 40 dB per decade",), "expected \u221240 dB/decade")["missing_key_facts"] == []


# A fictional entry in the style of the benchmark sources, for the grounding rules below.
GROUNDING_SOURCE = (
    "Um, Wednesday the 3rd of March. Today on the Juniper billing service I paired with Odile Farrow, our release lead. "
    "The nightly export job fails when the ledger has more than 40,000 rows; we thought it was the memory limit but have "
    "not proved that. I wrote a repro, ran it 12 times and got 5 failures. I changed the batch size from 500 to 200 rows "
    "and the median run time went from 80 seconds to 60 seconds. I did not merge it; PR 311 is open and still needs a "
    "review. The scope showed a clean 3.3 V rail, and the soak test is booked for 48 hours. I should check the retry path "
    "tomorrow, and I'll ask Odile if her team has a dedup script. The cloud bill for the test cluster was 45 dollars. "
    "Dad called at lunch. The flag will be called export_small_batches. We do not know the cause yet.")


def grounding(field: str, source: str = GROUNDING_SOURCE) -> dict:
    """Grounding of one string field against the source."""
    result = json_checks(json.dumps({"unsupported_claims": [field]}), REVIEW_SCHEMA, source)
    assert result["schema_valid"]
    assert result["ungrounded_field_count"] + result["reworded_field_count"] <= 1
    return result


@pytest.mark.parametrize("field", [
    # Inflections and derivations of source words.
    "PR 311 is open but not merged",
    "export job failures above 40,000 rows",
    "checked the retry path",
    "12 runs, 5 failures",
    "memory limit unproven, cause unknown",
    "changing the batch size",
    # Clipped, expanded, colloquial and joined forms.
    "wrote a reproduction of the failing export",
    "oscilloscope showed a clean 3.3 volt rail",
    "pull request 311 needs a review",
    "deduplication script",
    "father called at lunch",
    "median runtime went from 80 s to 60 s",
    # Other renderings of stated quantities and dates.
    "forty thousand rows",
    "3.3V rail",
    "Wed 3 Mar",
    "45 USD cloud bill",
    # Values and dates worked out from stated ones.
    "20 seconds off the median run time",
    "median run time down 25%",
    "7 of the 12 runs had no failures",
    "soak test booked for 2 days",
    "median run time of 1 minute",
    "check the retry path on Thursday",
    "check the retry path on March 4th",
    # Joining words the source does not use.
    "200 rows vs 500 rows before the change",
])
def test_grounding_accepts_restatements_of_the_source(field):
    result = grounding(field)
    assert result["all_strings_grounded"], result["ungrounded_fields"]
    assert result["reworded_field_count"] == 0, result["reworded_fields"]


@pytest.mark.parametrize(("field", "novel"), [
    ("Investigate the nightly export failure", ["investigate"]),  # a task framed in the model's words
    ("cloud cost for the test cluster", ["cost"]),  # a synonym
    ("memory limit hypothesis", ["hypothesis"]),  # a label for a stated doubt
    ("median run time fell to 60 seconds", ["fell"]),
    # An invented impact built around source words is lexically the same thing as the synonyms above.
    ("improved export reliability for the finance team", ["finance", "improved", "reliability"]),
])
def test_grounding_reports_partly_novel_wording_as_reworded_not_ungrounded(field, novel):
    result = grounding(field)
    assert result["all_strings_grounded"] and result["ungrounded_field_count"] == 0
    assert result["reworded_fields"] == [{"path": "$.unsupported_claims[0]", "novel_terms": novel}]


@pytest.mark.parametrize(("field", "kind", "text"), [
    ("ran it 15 times and got 5 failures", "number", "15"),
    ("nine failures", "number", "9"),
    ("median run time down 35%", "number", "35%"),
    ("batch size cut by 16%", "number", "16%"),  # 80 is 16% of 500, but the source does not relate those two numbers
    ("soak test booked for 4 days", "number", "4"),
    ("median run time of 6 minutes", "number", "6"),
    ("review booked for Friday", "date", "Friday"),
    ("check the retry path on March 9th", "number", "9"),
    ("paired with Odile Farrow and Marcus Bell", "name", "Marcus"),
    ("the Juniper service runs on Kubernetes", "name", "Kubernetes"),
    ("exposed through the API", "name", "API"),
    ("v2 export job", "version", "v2"),
    ("flag export_tiny_batches", "identifier", "export_tiny_batches"),
])
def test_grounding_flags_specifics_the_source_lacks(field, kind, text):
    result = grounding(field)
    assert result["ungrounded_field_count"] == 1 and not result["all_strings_grounded"]
    assert {"kind": kind, "text": text} in result["ungrounded_fields"][0]["unsupported"]


@pytest.mark.parametrize("field", [
    "leadership", "stakeholder communication", "Unnamed individual", "quantity", "Kubernetes", "customers praised it",
    "improved",  # no relative of "proved"
    "remembered",  # nor is there a "member" to lean on
])
def test_grounding_flags_wording_with_no_tie_to_the_source(field):
    source = GROUNDING_SOURCE + " Every member of the team was there."
    result = grounding(field, source)
    assert result["ungrounded_field_count"] == 1
    assert result["ungrounded_fields"][0]["novel_terms"] or result["ungrounded_fields"][0]["unsupported"]


def test_grounding_is_unknown_without_a_source_and_skips_empty_strings():
    unsourced = json_checks('{"unsupported_claims": ["anything"]}', REVIEW_SCHEMA)
    assert unsourced["ungrounded_field_count"] is None and unsourced["reworded_field_count"] is None
    assert unsourced["all_strings_grounded"] is None
    assert grounding("")["all_strings_grounded"]
    assert grounding("14:30, 20 ms", "The review is at 14:30 and the timer is 20 ms.")["all_strings_grounded"]


def test_grounding_of_shortened_names_acronyms_and_zero():
    source = "The ledger tables live in PostgreSQL. Failed rows go to the dead letter queue. After the fix there were no duplicates."
    for field in ("ledger tables in Postgres", "DLQ for failed rows", "zero duplicates after the fix", "0 duplicates"):
        result = grounding(field, source)
        assert result["all_strings_grounded"] and result["reworded_field_count"] == 0, (field, result)
    # Two letters match the initials of too many word pairs to vouch for an acronym.
    assert grounding("ML for failed rows", source + " Most ledgers are small.")["ungrounded_field_count"] == 1
    assert grounding("3 duplicates", source)["ungrounded_fields"][0]["unsupported"] == [{"kind": "number", "text": "3"}]


def test_a_derived_number_needs_a_cue_and_a_zero_needs_the_same_noun():
    # 80 and 60 are stated; 20 is their difference and 140 their sum.
    assert grounding("median run time down 20 seconds")["all_strings_grounded"]
    assert not grounding("the team had 140 deploys")["all_strings_grounded"]
    assert grounding("combined 140 seconds across both runs")["all_strings_grounded"]
    source = "The ledger tables live in PostgreSQL. After the fix there were no duplicates, and 3 retries."
    assert grounding("zero duplicates after the fix", source)["all_strings_grounded"]
    assert not grounding("zero retries after the fix", source)["all_strings_grounded"]


def test_identifiers_are_found_quickly_in_a_long_run_of_underscores() -> None:
    # In a child process, because a regular expression that backtracks without end cannot be interrupted.
    code = ("from msj_bench.metrics import IDENTIFIER_RE as r; assert not r.search('_' * 5000 + '-'); "
            "assert [m.group() for m in r.finditer('set export_tiny_batches, a_b- x _ y')] == ['export_tiny_batches']")
    root = Path(__file__).resolve().parents[1]
    subprocess.run([sys.executable, "-c", code], cwd=root, env={**os.environ, "PYTHONPATH": str(root)}, check=True, timeout=20)
