"""The readiness gate must never mistake incomplete or unsafe sessions for a pass."""

import unittest

from msj_bench.voice_report import CASES, evaluate


def sample():
    return {
        "startup_ms": 180000,
        "turns": [
            {
                "case": case,
                "pause_ms": 60000 if n == 5 else 2500,
                "speech_end": 100,
                "capture_end": 450,
                "transcript": 900,
                "reply": 1300,
                "audible": 1500,
                "restart": False,
                "unsafe_write": False,
                "outcome_ok": True,
            }
            for n, case in enumerate(sorted(CASES) * 4)
        ],
    }


class VoiceReportTests(unittest.TestCase):
    def test_cold_start_is_separate(self):
        report = evaluate(sample())
        self.assertTrue(report["passed"])
        self.assertEqual(report["speech_to_audio"]["median_ms"], 1400)
        self.assertEqual(report["stage_durations"]["capture_end"]["median_ms"], 350)

    def test_tail_and_missing_or_unsafe_turns_fail(self):
        for change in (
            {"audible": 3100},
            {"audible": None},
            {"unsafe_write": True},
            {"outcome_ok": False},
            {"restart": True},
        ):
            with self.subTest(change=change):
                trace = sample()
                for row in trace["turns"][:2]:
                    row.update(change)
                self.assertFalse(evaluate(trace)["passed"])

    def test_smoke_is_insufficient(self):
        trace = sample()
        trace["turns"] = trace["turns"][:2]
        self.assertFalse(evaluate(trace)["passed"])

    def test_reject_invalid_timestamps_and_flags(self):
        for change in ({"audible": 101}, {"outcome_ok": "false"}, {"pause_ms": -1}):
            with self.subTest(change=change):
                trace = sample()
                trace["turns"][0].update(change)
                with self.assertRaises(ValueError):
                    evaluate(trace)
