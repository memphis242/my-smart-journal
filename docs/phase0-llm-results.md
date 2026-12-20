# Phase 0 - LLM benchmark, synthetic set (2026-11-06)

12 fictional entries x 4 tasks (cleanup, summarize, extract, review) per model, RunPod Serverless
(llama.cpp worker, RTX A4500 class, $0.58/hr), temperature 0. All runs 48/48 OK. Flags re-scored with
the fixed faithfulness guard; remaining flags are reformatting (e.g. "2026-11-18" -> "18 November 2026",
"1.5 L" -> "1.5L"), not invented facts, on manual inspection.

| Model | Cleanup WER vs reference | Content preservation | Key-fact recall (cleanup / summary) | Flags/item (cleanup, summary, extract) | Summary length ratio | Extract latency s | $/entry, all 4 tasks |
|---|---|---|---|---|---|---|---|
| Qwen3.5-4B Q4_K_M | 0.107 | 0.93 | 0.75 / 0.86 | 0, 0, 0 | 0.92 | 4.8 | 0.0013 |
| LFM2.5-350M BF16 | 0.337 | 0.71 | 0.72 / 0.46 | 0, 0.33, 0 | 0.38 | 2.5 | 0.0006 |
| LFM2.5-1.2B Q8_0 | 0.335 | 0.76 | 0.76 / 0.49 | 0.42, 0.42, 0.17 | 0.54 | 2.9 | 0.0007 |
| Gemma-4-E2B Q8_0 | 0.077 | 0.94 | 0.77 / 0.88 | 0, 0, 0 | 0.81 | 5.0 | 0.0012 |
| Phi-4-mini Q8_0 | **0.034** | **0.98** | **0.97** / 0.74 | 0, 0.33, 0.17 | 0.90 | 8.4 | 0.0020 |
| Qwen3.5-4B Q8_0 | 0.089 | 0.94 | 0.78 / 0.86 | 0, 0, 0 | 0.92 | 6.5 | 0.0016 |

Cost excludes cold starts. Total RunPod serverless spend for the day (billing read): $0.28.

## Takeaways

- LFM2.5 (350M, 1.2B) drop too much content for cleanup; not viable as the main model.
- Phi-4-mini is the best cleanup model by a wide margin; Gemma-4-E2B and Qwen3.5-4B are the strongest
  summarizers (key-fact recall 0.86-0.88). 8-bit Qwen improves on 4-bit modestly.
- The summary prompt is too lenient: summaries are 80-92% of source length. Tighten before the next round.
- Next: human blind ratings (ratings-*.csv in each results dir), user recordings for STT, prompt tuning.

## 9. Summary prompt iterations (Gemma-4-E2B Q8_0, synthetic set, 12 items)

| Prompt | Style | Length vs source | Key-fact recall | Flags/entry |
|---|---|---|---|---|
| v1 (baseline) | short paragraph | 0.81 | 0.88 | 0 |
| v2 | 2-4 sentences, <= 1/3 length | 0.58 | 0.86 | 0 |
| v3 | ~1/4 length, dense | 0.58 | 0.85 | 0.08 |
| v4 | 3-5 terse bullets | 0.32 | 0.72 | 0.42 |
| **v5 (kept)** | ~half length, explicit must-keep list | 0.69 | **0.94** | 0 |

- The model does not follow numeric length targets; v2 and v3 land at the same length.
- Bullets compress hard but drop names, units and acronyms.
- v5's must-keep list (full names, acronyms, numbers with units, weekdays) raised recall. Some remaining misses are metric artifacts: "five" vs "5", and "12 cm" is the value the speaker corrected away from.
- Synthetic entries are ~115 words; real entries will be longer, so recheck length on the user's recordings.

## 10. Long entries and compilation (Gemma-4-E2B Q8_0)

Datasets: `bench/data/synthetic-long` (6 fictional dictated entries, 590-790 words) and `bench/data/compile` (3 fictional periods: monthly, quarterly, job-search; 8-10 cleaned entries each, with `not_accomplished` traps).

Summary prompt:

| Prompt | Long: length | Long: key facts | Short: length | Short: key facts | Flags |
|---|---|---|---|---|---|
| v5 (prose, must-keep list) | 0.36 | 0.84 | 0.69 | 0.94 | ~0 |
| **v6 (kept): Done / Open / Notes paragraphs** | 0.37 | 0.81 | 0.83 | 0.95 | 0 |

v6 keeps recall roughly level and separates completed work from plans, which compilation depends on; it runs long on very short entries.

Compile prompt (3 sets):

| Prompt | Key facts | Plan-as-accomplishment leaks | Valid evidence dates | Flags |
|---|---|---|---|---|
| v1 | 0.66 | 0.33 | 1.00 | 0.33 |
| v2 (truthfulness rules, exhaustive open_threads) | 0.77 | 0 | 0.67 | 3.0 |
| v2 + evidence_dates enum in schema | 0.81 | 0 | 1.00 | 2.67 |
| **v3 (kept): named people in STAR, sentence depth notes** | 0.79 | 0 | 1.00 | 0 |

- Constraining `evidence_dates` to an enum of the input dates (grammar decoding) removes malformed or invented dates entirely; the app must build this schema per request.
- v2 flags were title-case labels inside `depth_notes`, not invented facts.
- Remaining misses are mostly secondary people and investigation numbers; worth rechecking with the user's real entries and with blind ratings.

## 11. Larger models (current prompts: summary v6, compile v3)

| Model | Long summary key facts | Extraction key facts | Compile key facts | Cleanup WER | $/entry (4 short tasks) | tok/s |
|---|---|---|---|---|---|---|
| Gemma-4-E2B Q8_0 (baseline) | 0.81 | 0.79 | 0.79 | 0.077 | 0.0012 | 81 |
| Gemma-4-E4B Q8_0 | 0.65 | 0.64 | 0.85 | 0.055 | 0.0020 | 50 |
| Qwen3.5-9B Q8_0 | **0.93** | **0.86** | 0.72 | 0.11 | 0.0023 | 37 |
| Gemma-4-26B-A4B UD-Q4_K_XL (24 GB L4) | **0.95** | 0.70 | **0.83** | 0.071 | 0.0021 | 42 |

- E4B compresses long entries to 27% and drops specifics; one compile bullet inverted a latency regression into a "reduction".
- 26B-A4B (MoE, ~4B active): best long summary and compile recall, short summary recall 0.98 at 81% length, cleanup preservation 0.94; extraction recall is lower than Qwen. Its 2 compile "leaks" and all flags are metric false positives ("minus 10" vs "-10", "52 percent" vs "52%", "merged in 2.5.0" vs trap "released 2.5.0", corrected "6 hours" vs trap "4 hours"). Cold start from the staged volume took ~6 min (17 GB read from the network volume).
- Weights were staged with a short-lived CPU pod (huggingface_hub with Xet disabled; 8 GB RAM was OOM-killed with Xet) into llama.cpp's HF cache layout; llama.cpp used them without re-downloading.
- Large weights must be staged on the volume ahead of time rather than downloaded by a serverless worker on first request.
- The compile leak metric over-matches shared words ("6 hours to 40 minutes" vs. trap "4 hours to 40 minutes"); needs a numeric-aware check.

### Extraction prompt v2 (Gemma-4-26B-A4B)

v1 read "accomplishments with metrics" narrowly: it left `metrics` empty and skipped small personal actions, so most stated quantities were lost. v2 asks for exhaustive extraction, counts small personal actions as accomplishments, lists what belongs in `metrics` with examples, forbids empty `metrics` when a quantity is stated, and puts planned work with deadlines in `tags`.

| Model / prompt | Short key facts (12) | Long key facts (6) | Schema valid | Flags |
|---|---|---|---|---|
| 26B-A4B, extract v1 | 0.70 | - | 1.00 | 0 |
| Qwen3.5-9B, extract v1 | 0.86 | - | 1.00 | 0 |
| **26B-A4B, extract v2** | **0.97** | **0.90** | 1.00 | 0 |

- Long-entry extractions need 730-1280 output tokens; the bench default `max_tokens` is now 3072 (1024 truncated 2 of 6). The backend default is 4096.
- About $0.0017 per short entry and $0.003 per long entry for extraction.
- Decision: Gemma-4-26B-A4B for summary, extraction, review and compile; Phi-4-mini for cleanup.

## 12. Metrics v2 re-score (2026-12-18)

Before comparing quantizations, the metrics were made quantity-aware (`bench/README.md`, "Deterministic metrics") and the stored
Gemma-4-26B-A4B UD-Q4_K_XL outputs were re-scored with `msj_bench report`. No model was rerun.

| Task (set) | Metric | Stored (v1) | Re-scored (v2) |
|---|---|---|---|
| summarize (short, 12) | key facts | 0.984 | 0.992 (118/119) |
| summarize (short, 12) | flags/item | 0.083 | 0 |
| summarize (long, 6) | key facts | 0.955 | 0.954 (124/130) |
| summarize (long, 6) | flags/item | 0.5 | 0 |
| extract v2 (short, 11 OK) | key facts | 0.964 | 0.990 (104/105) |
| extract v2 (long, 6) | key facts | 0.899 | 0.900 (117/130) |
| compile (3) | key facts | 0.832 | 0.868 (46/53) |
| compile (3) | leaks | 2 | 0 of 14 |
| compile (3) | flags/item | 1.67 | 0 |

- Every v1 flag and both v1 compile leaks on this model were reformatting ("52%", "-10", "may", "Dad's", "Go-based") or shared
  words ("Stop 2 mode ... mA" against "2 mA", "6 hours to 40 minutes" against "4 hours to 40 minutes").
- "12 cm", "6.9" and "25 minutes" were key facts although the speaker corrected them away; they are now `superseded_values`.
  The short summaries still state two of them (new "stale values" column).
- v2 key facts are pooled over facts and need number and unit together, so some v1 hits that matched scattered words are now
  misses ("600 motor starts" against "600 starts").
- Review on cleanup candidates reported zero claims for all 12 items for both this model and Qwen3.5-9B, so it could not separate
  models; `--set review-traps` (24 candidates, 24 planted errors) replaces it for comparisons.
- The compile set grew from 3 to 6 periods (53 to 112 key facts, 14 to 31 traps); ids compile-01..03 are unchanged.

## 13. Quantization and Qwen4 round (2026-12-18)

One RTX PRO 6000 (96 GB) Pod, official llama.cpp `server-cuda12-b13449`, `--reasoning-budget 0`,
16k context, temperature 0. Qwen4's per-layer n-gram table stays in host RAM
(`-ot per_layer_token_embd=CPU`). Gemma UD-Q4_K_XL was run twice and every output was identical,
which shows only that run-to-run server noise is zero; it says nothing about how a difference
would hold on other entries. Qwen4 compile was re-run with `--max-tokens 6144` because Q4 and Q8
each hit the 3072 cap on one item; the Qwen4 compile columns below are from those reruns.
All numbers are the stored outputs re-scored with metrics v3 (`msj_bench report`).

| Config | GPU GiB | Cleanup WER | Summary recall (short / long) | Summary length (short / long) | Extract recall (short / long) | Compile recall | Compile leaks (of 31 traps) | Review traps found / false alarms | Decode tok/s |
|---|---|---|---|---|---|---|---|---|---|
| Gemma-4-26B-A4B UD-Q4_K_XL | 15.8 | 0.073 | 0.992 / 0.946 | 0.81 / 0.36 | 1.000 / 0.900 | 0.839 | 1 | 24/24 / 0 | 217 |
| Gemma-4-26B-A4B Q8_0 | 25.0 | 0.072 | 0.992 / 0.938 | 0.82 / 0.36 | 1.000 / 0.862 | 0.821 | 1 | 24/24 / 0 | 204 |
| Gemma-4-26B-A4B BF16 | 47.0 | 0.057 | 0.992 / 0.938 | 0.85 / 0.35 | 0.992 / 0.854 | 0.839 | 1 | 23/24 / 0 | 137 |
| Qwen4-35B-A3B UD-Q4_K_XL | 24.7 + 11.5 RAM | 0.038 | 1.000 / 0.992 | 0.97 / 0.53 | 0.992 / 0.931 | 0.964 | 1 | 24/24 / 1 | 184 |
| Qwen4-35B-A3B Q8_0 | 38.2 + 21.8 RAM | 0.036 | 1.000 / 0.992 | 0.95 / 0.51 | 1.000 / 0.954 | 0.991 | 2 | 24/24 / 1 | 181 |
| Qwen4-35B-A3B BF16 | 68 used + 41 RAM | 0.035 | 1.000 / 1.000 | 0.96 / 0.52 | 1.000 / 0.923 | 0.982 | 2 | 24/24 / 0 | 137 |

Differences below are per item against Gemma UD-Q4_K_XL with a 95% percentile bootstrap interval
over items. The sets hold 6 to 12 items and many comparisons were made, so an interval that
excludes zero is suggestive, not a significance test.

- Quantization: no detectable difference at this sample size (6-12 items, percentile bootstrap,
  many comparisons) for either model. Q8 and BF16 differ from Q4 by a point or two in both
  directions and every interval includes zero. The largest gaps are Gemma long-entry extraction
  (Q8 -0.038 [-0.098, 0.000], BF16 -0.045 [-0.106, +0.008]). Nothing here argues for more than 4-bit.
- Qwen4 over Gemma, intervals excluding zero for all three Qwen4 quants: compile recall +0.13 to
  +0.15 (better on 6/6 periods; Q4 +0.127 [+0.103, +0.152]), cleanup WER -0.034 to -0.038 (upper
  bounds -0.001 to -0.002, so barely; better on 6 and worse on 3-4 of 12 entries), long-summary
  recall +0.046 to +0.053 (better on 4/6, worse on 0). Long-entry extraction recall is higher for
  Qwen4 too, but only Q8's interval excludes zero.
- Qwen4 costs: summaries barely compress (95-97% of source length on short entries vs 81-85%;
  51-53% vs 35-36% on long ones), long-entry extraction rewords more (2.5-3 reworded fields per
  entry vs 0.5-0.7 under metrics v5; no field of either model is ungrounded), 2-3 short summaries
  and one extraction state a
  value the speaker corrected away (Gemma: none), compile needs more than 3072 output tokens, and
  decode is about 15% slower at 4-bit. Q4 needs a 32 GB GPU plus about 12 GB host RAM.
- Compile leaks do not separate the models: 1 to 2 of 31 traps each. On inspection the ones left are
  the metric over-matching, not plans reported as done: every config's hit on "migrated the fraud
  model to KServe" is a bullet about three other models migrated to KServe, and Qwen4 Q8/BF16 add
  "a workaround until 2.5.0 is released" (Q8 wrote "was released", which is the one arguable leak).
- Review traps do not separate the models either: 23-24 of 24 planted errors found, 0-1 false
  alarms on 12 clean controls. The set is too easy to rank these two.
- Qwen4 writes `**Done:**` markdown labels; the name guard strips emphasis.

Effect of metrics v3 on this round (v2 -> v3; anything not listed is unchanged, including every
Gemma number): Qwen4 compile recall 0.955 / 0.982 / 0.973 -> 0.964 / 0.991 / 0.982 and long-summary
recall for Q4 0.977 -> 0.992 and BF16 0.992 -> 1.000, all from reading U+2212 as a minus sign;
Qwen4 compile leaks 5 / 6 / 6 -> 1 / 2 / 2, because a sentence that marks an item as proposed,
planned or scheduled no longer counts as claiming it. The stricter checks (number next to its unit,
dropped minus signs, date parts as counts, one claim per planted error, specific markers) changed
no score on these outputs. No conclusion changed; the v2 note that Qwen4 had higher leak counts no
longer applies.

Effect of metrics v5 on this round (extraction grounding only; nothing else moves): through v4 a
field counted as ungrounded when any one of its words was missing from the entry, which gave
0.7-1.3 fields per short entry and 2.2-10 per long entry here. Reading all 137 fields that rule
flagged in the Q4 runs of this round and the later Muse Glimmer and low-reasoning runs against
their entries found no invented content in any of them: they are other forms of the entry's own
words ("merged" for "merge", "failure" for "fail"), synonyms ("cost" for "bill"), topic labels
and tasks framed in the model's words. v5 counts a field as ungrounded only for an unsupported
number, date, version, identifier or name, or when no content word of it has a relative in the
entry, and lists partly reworded fields in a separate, unranked column. Every Gemma 26B, Qwen4
35B and Muse Glimmer extraction scores 0 ungrounded fields under v5. The older small-model runs
keep theirs: LFM2.5 350M 34, LFM2.5 1.2B 25, Phi-4-mini 43 and Gemma E2B 1 field over 12 entries,
of which about two in three are invented on inspection and the rest are correct labels that share
no word with the entry. The rule is lexical, so it does not see a wrong value made of the entry's
own words: five long-entry extractions in the audited runs list a tool or value the speaker
corrected away (three of them, one Gemma's, keep "Looker" from "not Looker, on the Quill
dashboard"), and only the one whose discarded value the dataset names shows up, in the
stale-values column.
