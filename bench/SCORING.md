# Five-round benchmark scoring

Use the [repeated-run guide](REPEATED-RUNS.md) to collect one consistent configuration per series.
A series identifies a checkpoint, quantization and inference settings. Use the model's practical deployment
settings and low reasoning effort where supported. The long-recording weights are intentional.

## Getting a report

From `bench/`, use the benchmark Python environment. The following Bash example collects a single model.
Append paths for additional models to the same array to compare them.

```bash
state=/workspace/build/my-smart-journal-bench/muse
mapfile -t runs < <(python scripts/collect_repetitions.py "$state")
python -m msj_bench.composite --out-dir "$state/preview" "${runs[@]}"
```

The preview runs offline. Inspect `composite.md` and `composite.json` for coverage, component scores,
tool behavior and missing usage before spending money. The single-run reports and `msj_bench.ranking`
charts are diagnostics. Historical version 8 scores are on a different scale.

For the official comparison, explicitly enable the paid Claude Opus 5.5 Ask judge at low effort with
`--judge` and supply `ANTHROPIC_API_KEY` in the environment. This sends the fictional Ask
questions, candidate answers, relevant passages, rubric and retrieval traces to Anthropic.
Five passes contain 600 Ask turns per model before caching, skips or retries.

```bash
python -m msj_bench.composite --judge --out-dir "$state/graded" "${runs[@]}"
```

For the [Qwen4 judge comparison](../docs/model-comparisons/2027-01-01-qwen4-judges.md),
the lower-cost configuration uses `--judge --judge-model claude-haiku-5-5 --judge-effort medium`.
Use a separate report directory for each judge configuration. Model and effort apply to both
paid grading modes and are part of the verdict cache key.

Adding `--judge-suite` also submits fictional source transcripts, annotations and answers for semantic
summary and extraction grading. This can add 2,750 answers per model before caching, skips or retries.
The report labels the grading mode. Use the same mode for every comparison. The optional judge
replaces lexical fidelity with semantic coverage and a penalty for unsupported claims. It accepts
paraphrases and checks relationships, ownership, completion status and corrected values. Inspect the
private verdicts under `suite-verdicts/` and the Ask verdicts alongside the report for disagreements.
Cached judgments are reused unless `--fresh-judge` is set. Model generations are independent requests.
Only judge trusted benchmark outputs from the built-in fictional sets.

## Eligibility

Each series must have repetitions 1 through 5 for both sets, exactly one answer per required item and task,
and matching fixture, prompt and configuration metadata. Failed responses remain in the denominator.
A missing verdict cannot be replaced with an offline score. Each model must reach **60% fidelity separately**
on summarize, extract and judged Ask, averaged over the five repetitions. Falling below the floor on any one
task withholds the official Ask and composite scores. Diagnostic components remain visible. To study a
different threshold, use `--minimum-fidelity` with a fraction in (0, 1] and report that threshold.

## Weights and aggregation

| Component | Points | Measurement |
| --- | ---: | --- |
| Fidelity | 45 | Coverage of required facts with penalties for unsupported statements |
| Conciseness | 20 | Visible length relative to the task allowance |
| Agentic performance | 20 | Ask tool selection, retrieval, calls and citations |
| Inference efficiency | 15 | Generation tokens per answer or complete Ask turn |

For fidelity, conciseness and efficiency, summarize, extract and Ask each get one third of the weight.
Agentic performance comes entirely from Ask. Each suite task weights recordings 1, 2, 4 and 6 by
[length band](README.md#summarization-suite). Ask averages turns within cases, cases within categories,
then categories equally. The standalone Ask score uses the first three weights divided by 85.
See the [Ask scoring rules](ASK.md) for details. Optional nice-to-have rubric items are diagnostic.

For each usable response, efficiency is `2048 / (2048 + completion_tokens)`. The fixed 2,048-token
half-credit point is a policy choice. It is independent of the models entered in the comparison.
Count all generation attempts and tool-loop steps, including hidden reasoning when included in provider
usage. Reasoning is never added twice. Failed or unusable answers earn zero efficiency credit.
Missing or nonpositive usage on a usable answer withholds the official result. Tokenizers and reasoning
accounting vary by provider. Compare recorded latency, prompt usage and costs separately when choosing hardware.

The composite is the weighted sum in points, averaged over five rounds. The JSON includes the individual
round scores. Round SD is their sample standard deviation, which measures repeatability on these fixtures.
It does not estimate generalization to different journals. Single-round paired bootstrap intervals address
variation over fixtures separately. Standard and hard pipeline sets remain diagnostic checks.
