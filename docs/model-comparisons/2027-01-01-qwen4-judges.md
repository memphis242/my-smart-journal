# How much does judge choice change Qwen4's score?

Haiku 5.5 medium scored Qwen4 lower in every round. The 2.11-point composite gap
and 7.46-point Ask gap exceed the practical tolerances chosen before scoring
(1 and 3 points respectively). Keep the two judge configurations separate in rankings.

| Metric | Opus 5.5 low | Haiku 5.5 medium |
|---|---:|---:|
| Composite | 81.64 | 79.53 |
| Round standard deviation | 0.53 | 0.54 |
| Ask | 78.73 | 71.26 |
| Ask fidelity | 74.36 | 60.26 |
| Answers with unsupported claims | 209 | 320 |
| Unsupported claims | 255 | 403 |
| Missing valid verdicts after the initial pass | 1 | 25 |
| Estimated grading spend including retries | $12.24 | about $0.46 |

Both judges passed Qwen4 at the 60% per-task fidelity floor. Under Haiku the
Ask margin was just 0.26 points. The five paired composite differences
(Haiku minus Opus) were -1.66, -2.88, -2.51, -2.39 and -1.13.

## What changed

Both configurations graded the same five rounds of Qwen4-35B-A3B FP8 at low
reasoning effort, using metrics version 9 and Ask version 2. Each judged 595
answers. The same five missing or failed answers received deterministic scores.
Summarization and extraction used lexical scoring throughout. Judge model and
effort changed together, so this comparison cannot isolate their individual effects.

The judges agreed on 1,275 of 1,289 required rubric decisions. The larger
disagreement was in identifying unsupported claims. Haiku still flagged 308
answers versus Opus's 198 when restricted to the 578 answers graded without
additional quote instructions. This comparison measures agreement with Opus.
Determining accuracy requires an independent review of disputed claims.

## Validation and cost

The scorer rejected affirmative verdicts with untraceable quotes. After ordinary
retries, 17 Haiku answers needed a short verbatim quote reminder. One of those
needed a choice of exact excerpts from the answer for the quote field. The judge
retained control of all rubric decisions. These recovery requests used separate
cache keys. All final verdicts passed the same validator. The standard CLI does
not automatically perform these additional recovery steps.

Costs use the harness's token prices and recorded live usage across scoring
passes. They exclude any unreported preflight charges. No model generations
were repeated. See [scoring instructions](../../bench/SCORING.md) for judge options.

## Sonnet 5.6 Low pilot

Sonnet came within 0.27 Ask points of Opus on a matched sample. The pilot
used one complete Qwen4 conversation for each of 102 Ask cases across all 11
categories. Sorting by category and case ID, then shuffling the five round
indices in successive groups of five cases with Python seed 20270101, assigned
20, 20, 21, 20 and 21 cases to the respective rounds. Selection required
a verdict for each turn from both reference judges, without using their scores.

| Judge | Ask | Ask fidelity | Answers flagged | Unsupported claims |
|---|---:|---:|---:|---:|
| Opus 5.5 low | 78.64 | 73.56 | 43 | 54 |
| Sonnet 5.6 low | 78.90 | 74.06 | 38 | 48 |
| Haiku 5.5 medium | 71.35 | 59.79 | 59 | 77 |

All three rows use the same 120 turns with equal weighting by category and
then by case. One selected Haiku verdict needed extra quote instructions.
Sonnet matched Opus on 260 of 261 required rubric decisions and 91 of 120
decisions about whether an answer contained any unsupported claim. Its mean
absolute per-turn Ask difference from Opus was 7.28 points, compared with
12.32 for Haiku. Similar averages can conceal disagreements on individual
answers.

All 120 Sonnet turns received validated verdicts for an estimated $1.81 at
[Anthropic's published prices](https://platform.claude.com/docs/en/about-claude/pricing).
Use `--judge --judge-model claude-sonnet-5-6 --judge-effort low` for the full
comparison. A five-round composite requires scoring the remaining turns.
