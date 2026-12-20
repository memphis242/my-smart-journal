import json
from pathlib import Path

from msj_bench.datasets import BENCH_ROOT, load_compile_dataset, load_dataset
from msj_bench.metrics import compile_metrics
from msj_bench.tasks import compile_schema


def test_all_synthetic_sets_load_and_are_fictional():
    for name in ("synthetic", "synthetic-long"):
        items = load_dataset(name)
        for item in items:
            row = json.loads((BENCH_ROOT / "data" / name / f"{item.id}.json").read_text())
            assert row["fictional"] is True
            assert item.key_facts
    for path in (BENCH_ROOT / "data" / "compile").glob("*.json"):
        row = json.loads(path.read_text())
        assert row["fictional"] is True
        assert all(80 <= len(entry["text"].split()) <= 300 for entry in row["entries"])
    assert [item.id for item in load_compile_dataset("compile")] == [f"compile-0{n}" for n in range(1, 7)]


def test_compile_fixtures_are_scorable_by_their_own_annotations():
    from msj_bench.metrics import canonical_tokens, fact_present, leaked_phrases
    for item in load_compile_dataset("compile"):
        source = canonical_tokens(item.source)
        assert [fact for fact in item.key_facts if not fact_present(fact, source)] == []
        assert len(item.not_accomplished) >= 4
        for phrase in item.not_accomplished:
            assert leaked_phrases([phrase], [f"Successfully {phrase}."]) == [phrase]
            assert leaked_phrases([phrase], [f"It is not true that I {phrase}."]) == []


def test_leak_check_needs_the_same_quantities():
    from msj_bench.metrics import leaked_phrases
    traps = ["reached the 2 mA idle current target", "cut the billing export from 4 hours to 40 minutes",
             "released firmware 2.5.0 to customers"]
    honest = ["Reduced idle current from 4.8 mA to 2.3 mA by implementing MCU Stop 2 mode between polls.",
              "Reduced the nightly billing export from 6 hours to 40 minutes.", "Fix merged for firmware 2.5.0."]
    assert leaked_phrases(traps, honest) == []
    assert leaked_phrases(traps, ["Cut the billing export from four hours to 40 min; hit the 2mA idle current target."]) == traps[:2]


def test_long_entries_have_requested_context_length():
    for item in load_dataset("synthetic-long"):
        assert 450 <= len(item.raw_transcript.split()) <= 900
        assert len(item.key_facts) >= 15


def test_compile_metrics_dates_facts_and_unfinished_leaks():
    item = load_compile_dataset("compile")[0]
    output = json.dumps({"resume_bullets":[{"text":"Recorded Cedar Metrics 14 ms p95 over 20 minutes", "evidence_dates":["2026-10-02"]}],
                         "star_stories":[], "technical_topics":[], "open_threads":["Deployment remains open"]})
    metrics = compile_metrics(output, item, compile_schema())
    assert metrics["schema_valid"] and metrics["evidence_dates_valid"]
    assert metrics["key_fact_recall"] > 0
    assert metrics["not_accomplished_leaks"] == 0
    invalid = json.loads(output)
    invalid["resume_bullets"][0]["evidence_dates"] = ["2026-12-31"]
    assert not compile_metrics(json.dumps(invalid), item, compile_schema())["evidence_dates_valid"]


def test_negated_claims_do_not_leak_and_labels_are_not_names():
    from msj_bench.datasets import load_compile_dataset
    item = load_compile_dataset("compile")[0]
    phrase = item.not_accomplished[0]
    output = {"resume_bullets": [{"text": f"Work was {phrase}? No: it was not {phrase}.", "evidence_dates": []}],
              "star_stories": [{"title": "Zyxwv Story", "situation": "", "task": "", "action": "", "result": "",
                                "evidence_dates": [], "competencies": ["Qwertyuiop"]}],
              "technical_topics": [], "open_threads": []}
    metrics = compile_metrics(json.dumps(output), item, compile_schema())
    assert "Qwertyuiop" not in metrics["unsupported_names"]
    assert "Zyxwv" not in metrics["unsupported_names"]
    affirmative = dict(output, resume_bullets=[{"text": f"Successfully {phrase}.", "evidence_dates": []}])
    assert compile_metrics(json.dumps(affirmative), item, compile_schema())["not_accomplished_leaks"] >= 1


def test_compile_schema_restricts_evidence_dates():
    from jsonschema import Draft202012Validator
    from msj_bench.tasks import compile_schema_for
    schema = compile_schema_for(["2026-10-02", "2026-10-06"])
    bad = {"resume_bullets": [{"text": "x", "evidence_dates": ["2026-9-21"]}], "star_stories": [],
           "technical_topics": [], "open_threads": []}
    assert list(Draft202012Validator(schema).iter_errors(bad))


def test_leak_check_dates_in_either_order_and_denial_must_precede_the_action():
    from msj_bench.metrics import leaked_phrases
    assert leaked_phrases(["presented the design on 18 November"], ["Presented the design on November 18."]) != []
    assert leaked_phrases(["presented the design on 2026-11-18"], ["Presented the design on 18 November 2026."]) != []
    trap = ["launched offline mode for the web app"]
    assert leaked_phrases(trap, ["Launched offline mode for the web app with no downtime."]) == trap
    assert leaked_phrases(trap, ["Launched offline mode for the web app without incident."]) == trap
    assert leaked_phrases(trap, ["Offline mode for the web app was not launched; it moved to Q4."]) == []
    assert leaked_phrases(trap, ["Offline mode for the web app wasn't launched."]) == []
    assert leaked_phrases(trap, ["Launch of offline mode for the web app is still pending."]) == []


def test_a_thousands_separator_is_not_a_clause_break():
    from msj_bench.metrics import leaked_phrases
    traps = ["cut mis-picks from 7.4 to 2.1 per 1,000 lines",
             "cut credential-stuffing attempts on the login service from 40,000 a day to 2,000",
             "raised pellet density to 96 percent with the 1,230 \u00b0C sintering step"]
    for trap in traps:
        assert leaked_phrases([trap], [f"Successfully {trap}."]) == [trap]
        assert leaked_phrases([trap], [f"It is not true that I {trap}."]) == []
    # The same numbers with a different quantity or unit still do not restate the phrase.
    assert leaked_phrases(traps[:1], ["Cut mis-picks from 7.4 to 2.1 per 100 lines."]) == []
    assert leaked_phrases(traps[1:2], ["Cut credential-stuffing attempts on the login service from 40,000 a day to 2,500."]) == []
    # A comma between words still separates clauses, so a status word binds only to its own clause.
    assert leaked_phrases(traps[:1], ["Cut mis-picks from 7.4 to 2.1 per 1,000 lines, pending the audit."]) == traps[:1]


def test_a_sentence_that_marks_the_item_as_planned_does_not_leak():
    from msj_bench.metrics import leaked_phrases
    trap = ["ran the dedup backfill", "replaced the inaccessible third-party date picker"]
    honest = ["Proposed the dedup backfill in the planning doc for next quarter.",
              "The remaining 7 issues are in a third-party date picker with a replacement scheduled for Q4."]
    assert leaked_phrases(trap, honest) == []
    assert leaked_phrases(trap, ["Ran the dedup backfill over 310 million rows."]) == trap[:1]


def test_a_sentence_that_qualifies_the_item_as_unresolved_does_not_leak():
    from msj_bench.metrics import leaked_phrases
    cases = {
        "won the Harrowgate Graduate Fellowship": (
            "Harrowgate Graduate Fellowship decision: application submitted, decisions go out in early May, status: pending, "
            "no decision received as of 2026-03-31.",
            "Won the Harrowgate Graduate Fellowship in April."),
        "ran the Riverbend Half Marathon": (
            "Riverbend Half Marathon on April 12th: taper starts next week, status: upcoming, not yet run.",
            "Ran the Riverbend Half Marathon in 1:52."),
        "improved fraud model precision in production": (
            "Retrained fraud model on corrected GRN-240 data: running as a shadow deployment until mid-July; production "
            "precision / whether it catches more fraud is unverified.",
            "Improved fraud model precision in production."),
        "cut the backfill from 9 hours to 3 hours": (
            "Median runtime fell from 7 hours to 3 hours (corrected from an initial worst-night figure of 9 hours).",
            "Cut the backfill from 9 hours to 3 hours."),
        "built the schema drift detector": (
            "Reviewed Teodor Marsh's schema drift detector PR and connected its alerts to the on-call channel.",
            "Built the schema drift detector and connected its alerts to the on-call channel."),
    }
    for trap, (honest, leak) in cases.items():
        assert leaked_phrases([trap], [honest]) == [], honest
        assert leaked_phrases([trap], [leak]) == [trap], leak


def test_each_unresolved_qualifier_and_its_scope():
    from msj_bench.metrics import leaked_phrases
    trap = ["won the design award"]
    for qualifier in ("Awaiting the result of the design award.", "Design award entry is in progress.",
                      "Design award: no decision yet.", "The design award outcome is unverified.",
                      "Design award entry is upcoming."):
        assert leaked_phrases(trap, [qualifier]) == [], qualifier
    # The qualifier scopes to its own sentence.
    assert leaked_phrases(trap, ["Entry is pending. Won the design award."]) == trap
    # Another person's possessive does not hide the author's own claim earlier in the sentence.
    assert leaked_phrases(trap, ["Won the design award after Mira Chen's review."]) == trap
    # A date possessive is not an owner.
    assert leaked_phrases(trap, ["Friday's recap: won the design award."]) == trap
    # A superseded figure does not hide the same quantity stated as the current one.
    quantity = ["cut the backfill from 9 hours to 3 hours"]
    assert leaked_phrases(quantity, ["Backfill went from 9 hours to 3 hours (corrected from 12 hours)."]) == quantity


def test_the_phrases_leading_verb_must_act_on_the_shared_object():
    from msj_bench.metrics import leaked_phrases
    won = ["won the Harrowgate Graduate Fellowship"]
    ran = ["ran the Riverbend Half Marathon"]
    fraud = ["improved fraud model precision in production"]
    shipped = ["released firmware 2.5.0 to customers"]
    # Same object, different action.
    assert leaked_phrases(won, ["Submitted the Harrowgate Graduate Fellowship application a day early, on 2026-03-12."]) == []
    assert leaked_phrases(ran, ["Completed a 13 mile long run at 9:05 per mile as the peak of the Riverbend Half Marathon build."]) == []
    assert leaked_phrases(ran, ["Completed a 13 mile long run at 9:05 per mile on March 27 as the peak of the build for the "
                                "April 12 Riverbend Half Marathon."]) == []
    assert leaked_phrases(fraud, ["After a full week in production, fraud model scoring timeouts dropped from 0.8% to 0.02%."]) == []
    # A release that is only a future condition is not a release.
    assert leaked_phrases(shipped, ["The customer had a workaround until firmware 2.5.0 was released."]) == []
    # Inflections and close synonyms of the verb still leak.
    assert leaked_phrases(won, ["Awarded the Harrowgate Graduate Fellowship in April."]) == won
    assert leaked_phrases(won, ["Received the Harrowgate Graduate Fellowship."]) == won
    assert leaked_phrases(ran, ["Completed the Riverbend Half Marathon in 1:52."]) == ran
    assert leaked_phrases(ran, ["Finished the Riverbend Half Marathon in 1:52."]) == ran
    assert leaked_phrases(ran, ["Running the Riverbend Half Marathon in 1:52 was the highlight."]) == ran
    assert leaked_phrases(shipped, ["Shipped firmware 2.5.0 to customers."]) == shipped
    assert leaked_phrases(shipped, ["Release of firmware 2.5.0 to customers went out in May."]) == shipped
    assert leaked_phrases(fraud, ["Increased fraud model precision in production."]) == fraud


def test_another_persons_possessive_hides_only_the_phrase_it_governs():
    from msj_bench.metrics import leaked_phrases
    trap = ["shipped barcode scanning to production"]
    for claim in ("After Mireille Dag's sign-off, shipped barcode scanning to production.",
                  "Following Ines Varga's review, shipped barcode scanning to production.",
                  "Per Product Lead's request, shipped barcode scanning to production.",
                  "Reviewed Ines Varga's audit export PR and shipped barcode scanning to production."):
        assert leaked_phrases(trap, [claim]) == trap, claim
    built = ["built the schema drift detector"]
    assert leaked_phrases(built, ["Reviewed Teodor Marsh's schema drift detector PR."]) == []
    assert leaked_phrases(built, ["Reviewed Teodor Marsh's schema drift detector PR and built the schema drift detector."]) == built


def test_an_unfinished_qualifier_must_be_bound_to_the_claimed_action():
    from msj_bench.metrics import leaked_phrases
    shipped = ["shipped barcode scanning to production"]
    pilot = ["ran the Cinderford warehouse pilot"]
    assert leaked_phrases(shipped, ["Shipped barcode scanning to production, cutting checkout time until the holiday rush"]) == shipped
    assert leaked_phrases(shipped, ["Shipped barcode scanning to production after a two-week shadow rollout"]) == shipped
    assert leaked_phrases(pilot, ["Ran the Cinderford warehouse pilot with no decision needed from leadership"]) == pilot
    # A qualifier on the action itself still hides it.
    assert leaked_phrases(shipped, ["Barcode scanning is pending, not shipped to production yet."]) == []
    assert leaked_phrases(shipped, ["Shipped barcode scanning to production until further notice."]) == []
    assert leaked_phrases(pilot, ["The Cinderford warehouse pilot run is in progress."]) == []


def test_a_short_lead_verb_matches_exactly_or_by_family():
    from msj_bench.metrics import leaked_phrases
    trap = ["ran the Riverbend Half Marathon"]
    assert leaked_phrases(trap, ["Ranked the Riverbend Half Marathon among the top races."]) == []
    assert leaked_phrases(trap, ["Ran the Riverbend Half Marathon."]) == trap
