# Phase 0 journal benchmarks

A Python 3.14 harness for comparing STT and small LLMs on journal material.
The committed dataset contains 12 clearly fictional entries about software,
embedded engineering, school, and personal activities. There are no recordings
or real personal records in the synthetic dataset. Each JSON entry contains a
raw dictated-style transcript, a cleaned reference, key facts, and a fictional
marker. The raw texts include repetitions, fillers, units, Unicode names,
negations, uncertain outcomes, and explicit self-corrections.

Start with [PC and DeepInfra runs](REPEATED-RUNS.md) and the [five-round composite](SCORING.md).
Single-run scores and charts are diagnostics.

## Setup

Run from `/workspace/worktree/my-smart-journal/phase0`. Dependencies, including
transitive dependencies and test tooling, are pinned in `requirements.txt`.
An editable install reads the worktree's prompts, schema, config, and fixtures.

```sh
export PYTHONDONTWRITEBYTECODE=1
export PIP_CACHE_DIR=/workspace/build/my-smart-journal-phase0/pip-cache
python3 -m venv /workspace/build/my-smart-journal-phase0/.venv
source /workspace/build/my-smart-journal-phase0/.venv/bin/activate
python -m pip install -r bench/requirements.txt
python -m pip install --no-build-isolation --no-deps -e ./bench
python -m msj_bench --help
```

The venv is already created for this worktree. Keep generated outputs outside
source control. The default results root is
`/workspace/build/my-smart-journal-phase0/results`. Override it with `--out-dir`
or `[output].out_dir` in TOML. A source-tree output path is rejected.

## Running benchmarks

The following RunPod commands submit paid jobs. Unit tests and `--help` do not.
Set `RUNPOD_API_KEY` in the worktree's gitignored `.env`, or in the environment.
Only benchmark commands load that exact `.env`; existing environment variables
have precedence. Credentials are not stored in result files, and remote error
bodies and HTTP request headers are never printed. `OPENAI_API_KEY` is optional
for a local server that requires authentication.

```sh
# Smoke first: python -m msj_bench llm --set synthetic --limit 1 --tasks cleanup --label <label>
python -m msj_bench llm --set synthetic \
  --tasks cleanup,summarize,extract,review --backend runpod \
  --label qwen3.5-4b-q4-k-m

python -m msj_bench stt --set user --label whisper-turbo

python -m msj_bench llm --set synthetic --backend openai \
  --base-url http://127.0.0.1:8080/v1 --model local-model \
  --tasks cleanup,summarize,extract,review --label local-cpu
```

### One model configuration on a Pod (llama-server)

`scripts/model_round_openai.sh` runs everything one configuration needs for a
comparison: a one-item smoke run, then the short set (cleanup, summarize,
extract, review), the long set (summarize, extract), the compile set, and the
review traps. `MSJ_BENCH_HARD=1` adds the hard sets (see "Hard sets");
`MSJ_BENCH_SUITE=1` adds the summarization suite (see "Summarization suite").
`MSJ_BENCH_SUITE_MAX_TOKENS` sets its output cap; `MSJ_BENCH_SUITE_RESUME`
passes an existing run directory to `--resume` for that suite run. Use
`MSJ_BENCH_SUITE=only` to run the smoke test and resume the suite alone.
Start the server with one slot, an explicit context, Jinja
templates, thinking off and an API key, for example
`llama-server -hf <repo>:<quant> --jinja --reasoning-budget 0 -c 16384 -np 1 --api-key "$KEY" --host 0.0.0.0 --port 8080`.

```sh
export OPENAI_API_KEY=...   # the --api-key value; never printed or written to results
bench/scripts/model_round_openai.sh gemma-4-26b-a4b-q8_0 Q8_0 https://<pod-id>-8080.proxy.runpod.net/v1
```

The second argument must be a substring of the model id the server lists at
`/v1/models`; it is checked before any generation, so a Pod still serving the
previous quantization fails at once. The same check runs for
`--backend openai --expect-model` in general. `run.json` records the listed
models with llama.cpp's size and parameter counts, plus `/props` (context per
slot, slot count, model file name, chat template hash). Set
`MSJ_BENCH_STREAM=1` (CLI: `--stream`) if the HTTP proxy answers 524 on long
generations; RunPod's proxy allows about 100 s per response.

Thinking stays disabled through `chat_template_kwargs.enable_thinking=false`.
A template that ignores the switch is detected per item from any of: a
nonempty `reasoning_content`, reasoning markup in the answer, or more
completion tokens than the visible text can hold. Such an item is recorded as
an error (counts only, no text) unless `--allow-thinking` is given, which
records `thinking_detected` instead.

### One round on a B200 (vLLM)

`scripts/vllm_b200_round.sh muse|qwen4` is the fast way to run any of these sets: it starts a B200 Pod with vLLM and
the model's drafter, runs `model_round_openai.sh` with 128 items in flight, and always deletes the Pod (a separate
timer deletes it after `MSJ_POD_MAX_MINUTES`, default 75, if the script dies). It needs `runpodctl` signed in with a key
that may manage Pods. The same variables choose the sets: `MSJ_BENCH_SUITE=only` for the summarization suite,
`MSJ_BENCH_SUITE=1 MSJ_BENCH_HARD=1` for everything. Starting the Pod can take over 20 minutes, so put every set you
want into one round.

It uses `--json-mode prompt`: the schema is written into the prompt, each structured answer is validated, and an
invalid one goes back to the model with the violated constraints, up to `--json-retries` times (default 2).
vLLM's own schema enforcement was measured at about 730 tokens/s for extraction against 11,900 without it, and
some answers were invalid all the same. `performance.attempts` records how many requests each answer took. Quality
scores compare with one-at-a-time runs of the same quantization; per-request timings do not.

### Many models on one Pod (vLLM)

`scripts/model_sweep.py` runs five repetitions of every set (standard, hard, summarization suite, Ask) for each model of
[sweep.toml](sweep.toml) on a single B200 Pod. A small supervisor (`scripts/pod_supervisor.py`) takes the place of
`vllm serve` in the image: it downloads the next models' weights while the current one is benchmarked, and changing
models only restarts vLLM from the Pod's own disk. `sweep.toml` holds each model's checkpoint, server arguments and
the sampling settings its supplier recommends, with their source.

```sh
export MSJ_BENCH_PYTHON=...      # an interpreter with requirements-ask.txt and the embedding model
scripts/model_sweep.py plan                        # time and cost at the current price; starts nothing
scripts/model_sweep.py run --state DIR --models gpt-oss-20b   # one model first
scripts/model_sweep.py run --state DIR             # the rest; a repeated command skips models that are done
```

`run` starts a paid Pod and deletes it at the end. The Pod also deletes itself after `--max-minutes` (default: the high
estimate) and after 20 minutes without contact, for example when this machine sleeps. A model that fails is recorded
in `DIR/state.json`, with results under `DIR/<model>/repetition-N/attempt-M/`. The sweep continues after failures.

Built-in sets are `synthetic`, `synthetic-long`, `compile`, `review-traps`,
their `-hard` variants, `summarize-suite`, and `user`. You can also pass a JSON
file or a directory containing JSON entries or paired recordings.
See [the private-data layout](data/user/README.md).
JSON accepts one object or an array. Required fields are `id` and
`raw_transcript`; optional fields are `reference_cleaned`, `key_facts` (strings),
`superseded_values` (values the speaker corrected away; they must not be key
facts), and `audio` (a relative file path or HTTP(S) URL). IDs must be unique. Directory
loading checks recording/reference pairs and skips recordings already named in
a JSON manifest. STT requires audio on every item. The text-only synthetic set
cannot serve as an STT benchmark until corresponding recordings are supplied.

`--label` names a run for comparison; it does not swap the endpoint's model.
Swap RunPod models out of band, then supply a fresh label. The requested model
and the server's returned `model` are recorded separately. A missing returned
model is `null`, never inferred from the label. The candidates in
[config.toml](config.toml) are informational and never trigger downloads or
endpoint changes. Candidate file names follow these repository listings:
[350M](https://huggingface.co/LiquidAI/LFM2.5-350M-GGUF/tree/main),
[1.2B](https://huggingface.co/LiquidAI/LFM2.5-1.2B-Instruct-GGUF/tree/main),
[E2B](https://huggingface.co/unsloth/gemma-4-E2B-it-GGUF/tree/main),
[Phi](https://huggingface.co/unsloth/Phi-4-mini-instruct-GGUF/tree/main),
[Qwen](https://huggingface.co/unsloth/Qwen3.5-4B-GGUF/tree/main), and
[E4B](https://huggingface.co/unsloth/gemma-4-E4B-it-GGUF/tree/main).

Config controls endpoint IDs, RunPod API base, GPU hourly rate (default $0.58),
request/job timeouts, polling backoff, and the output token cap. `--config`
selects a different TOML file; `--model` changes the requested model ID and
`--max-tokens` overrides the LLM cap. Temperature is fixed at zero. RunPod uses
`/run`, then `/status/{id}` with capped exponential polling intervals. Deadline
expiry, interrupted polling, or a polling failure requests `/cancel/{id}`.
Cancellation failures are reported explicitly and require dashboard inspection.
If submission fails before returning a job ID, the harness cannot cancel an
unknown job; inspect the dashboard before retrying. HTTP submissions are never
automatically retried, to avoid duplicate paid jobs. The total polling deadline
starts before submission; individual HTTP phase timeouts also apply.

The faster-whisper request uses `audio` for URLs and `audio_base64` for local
recordings, plus `model = "turbo"`. The RunPod LLM request uses
`openai_route = "/v1/chat/completions"` and `openai_input` with an explicit
`max_tokens` and `extra_body.chat_template_kwargs.enable_thinking = false`.
For direct OpenAI-compatible HTTP, that SDK-style extra body is flattened to
`chat_template_kwargs`. Extract and review request OpenAI-style
`response_format.type = "json_schema"` with a strict JSON schema. Local servers
must support these fields; unsupported requests fail visibly rather than
silently dropping constraints. No streaming is used.

## Tasks and results

Each LLM task has a separate prompt under `prompts/`. Cleanup removes
speech disfluencies without changing facts. Summarize produces a shorter
first-person paragraph. Extract returns projects, skills/technologies,
accomplishments with metrics, people/roles, and tags according
to [the schema](schemas/extraction.schema.json). Prompts distinguish completed
work from plans and resolve explicit corrections to the final value.

Review takes the raw source plus that run's cleanup output and returns
`{"unsupported_claims": [...]}`. It runs after cleanup regardless of task-list
order. If cleanup failed, review is recorded as an error without a request.
When review is selected without cleanup, each item's cleaned reference is used
as the candidate; it must exist before any requests are made. Results record
the actual candidate and its origin. Neither candidate has known errors, so on
these sets review only yields a claim count to inspect.

`--set review-traps --tasks review` gives review a ground truth. Each
synthetic entry appears twice: its cleaned reference unchanged (a clean
control, where every reported claim is a false alarm) and the same reference
with two planted errors from `data/review-traps/traps.json` (changed numbers
and units, dropped negations, plans stated as done, reverted corrections,
invented names). A planted error counts as found when one reported claim
contains all words of any of its `markers`; one claim credits at most one
error. A one-word marker must be a word the candidate uses only inside the
planted error (a test enforces this), so generic words cannot earn credit.

A run creates `<UTC timestamp>-<label>/` containing:

- `run.json`: metadata, requested model, endpoint ID, dataset hash, prompt/schema
  hashes, config hash, task list, token cap, and hourly rate. Dataset hashes cover
  transcript/reference/fact text and audio paths, not audio file contents.
- `results.jsonl`: one record per item/task, flushed after each item/task, with
  source, output, returned model, metrics, timings, token counts, job/worker IDs,
  and finish reason. Review records also include their candidate. Failures are
  separate records with actionable errors; other items/tasks continue.
- `summary.json` and `summary.md`: per-task aggregates and a Markdown table.
- `ratings-<task>.csv` and `ratings-<task>-key.json`: human-rating material with
  identities kept separately. Failed tasks have empty sheets if no output exists.

Exit status is 0 for a completed run, 1 for configuration/request failures, and
130 for interruption. Invalid extract/review JSON is a measured model-quality
failure with diagnostic metrics, not a transport failure. A `length` finish
reason sets `truncated = true`; increase the token cap if needed. Completed
records and a partial summary are retained on interruption. Run directories
are created with mode 0700 and text-result/key files use mode 0600. Files contain
journal text; treat the build results as private data as well.

## Hard sets

The standard sets no longer separate the strongest models: they find every
planted review error, keep every key fact and leak no unfinished work. Four
further built-in sets make the same tasks harder in ways a journal really is
hard. They are new sets with their own item ids, so runs on the standard sets
stay comparable. All of it is invented.

| Set | Items | Tasks | What is harder |
| --- | --- | --- | --- |
| `compile-hard` | 7 periods of 13-16 entries, 66 unfinished items | compile | 9-10 unfinished items per period whose real status is stated once and plainly, or follows only from two entries: a target reported as the result, part of a scope, a colleague's work (the colleague has a name close to someone else's), a plan repeated later, a change that was rolled back or rejected, a figure a later entry corrects, an earlier stage (merged but not released, staging but not production), a pending decision, a failed attempt. Later entries mention several of them in a neutral or positive tone. |
| `review-traps-hard` | 12 candidates: 6 clean controls and 6 with 16 planted errors | review | Candidates are the cleaned references and the reference summaries of the two sets below. Errors are small: a date off by one, the two similar names exchanged, two figures of the entry exchanged, a dropped "not", a corrected-away value brought back, a guess stated as a finding, a pledge stated as paid. |
| `synthetic-hard` | 2 dictated entries of 350-430 words | cleanup, summarize, extract, review | Several corrections per entry (at once, paragraphs later, a unit slip, a recount), a pair of near-duplicate names or part numbers, a date the speaker has to sort out, a double-check that confirms the first value, and plans, guesses and other people's work next to what was done. |
| `synthetic-long-hard` | 2 dictated entries of 2,000-2,400 words | summarize, extract | The same over a long, rambling memo: values corrected far from where they were first said, facts that need two distant passages, 60 key facts per entry spread to the end. |

The first two are sized to compare models: pooled over items, 66 unfinished
items and 16 planted errors. The two journal sets are small. They supply the
sources and candidates of the review traps, and with two entries each their
own tables show how a model handles such an entry, not a difference between
models (the report prints no interval below 6 items).

```sh
python -m msj_bench llm --set synthetic-hard --limit 1 --tasks cleanup,extract --label <label>   # smoke
python -m msj_bench llm --set synthetic-hard --label <label>-hard --series <label>
python -m msj_bench llm --set synthetic-long-hard --tasks summarize,extract --label <label>-long-hard --series <label>
python -m msj_bench llm --set compile-hard --tasks compile --label <label>-compile-hard --series <label>
python -m msj_bench llm --set review-traps-hard --tasks review --label <label>-review-traps-hard --series <label>
```

`scripts/model_round_openai.sh` runs these four after the standard sets with
`MSJ_BENCH_HARD=1`, and instead of them with `MSJ_BENCH_HARD=only` (after the
same one-item smoke run). The prompts and outputs are longer than on the
standard sets: the longest prompt is about 4,300 tokens (a
`synthetic-long-hard` entry with its summary, as a review), a `compile-hard`
period is 2,200-2,700 tokens against 1,600-2,500 for `compile`, and a model
that reasons can spend more than 12,000 tokens on one compilation or one long
extraction. Start the server with a context that holds the longest prompt plus
the output cap, for example `-c 32768`, and give the hard sets their own cap
with `MSJ_BENCH_HARD_MAX_TOKENS=16384` (CLI: `--max-tokens`). An answer cut off at
the cap is recorded as truncated and usually fails its schema check, which
counts against the model, so compare models at the same cap.

Scoring uses the metrics below without changes, and `report` re-scores stored
runs of these sets like any built-in set. Three points differ in practice:

- **Stale values and inference.** Every entry lists the values its speaker
  corrected away (`superseded_values`); "Stale values" in the summarize and
  extract tables counts the ones an answer still states. Entries also contain
  figures that invite arithmetic or guessing (a total, a difference, a
  percentage, a job title nobody stated). An answer that states one is caught
  by the flags and, for extract, by the grounding check; `tempting_inferences`
  in each file names them, as documentation.
- **Review.** A planted error counts as found when a claim contains all words
  of one of its markers, as on `review-traps`. Each candidate kind has its own
  item ids: `<entry>-cleaned-clean`, `<entry>-cleaned-seeded`,
  `<entry>-summary-clean`, `<entry>-summary-seeded`.
- **Compile.** Score this set with `report --leak-judge both`. The token check
  cannot follow these periods: it reports an honest "moved three of five
  services" as the unfinished "migrated the billing service", and it misses
  "got CI under 10 minutes" for "cut the CI pipeline to under 10 minutes". The
  LLM judge (next section) reads the entries; `compile-hard` is one of the two
  sets it may be sent. On two periods (`compile-hard-01` and `compile-hard-10`)
  it cleared the reference compilation and reported all nine unfinished items
  of a compilation that claims each of them in words of its own; that check is
  `test_judge_reads_a_hard_period` in `tests/test_leak_judge_live.py`.

Each file also holds what a perfect answer looks like, which the loaders
ignore: `reference_cleaned` and `reference_summary` for entries,
`reference_output` and `not_accomplished_notes` (kind, real status, deciding
entries) for periods, and `kind`, `example_claims` and `note` for planted
review errors. `tests/hard_fixture_checks.py` checks every file against the
metrics: each key fact and superseded value is stated in the entry, the
references score full recall with no stale value, flag, ungrounded string or
leak, each planted error is credited to a claim that quotes it and to no claim
about another sentence, and a flawed answer (stale values restated, unfinished
items claimed, nothing reported) loses the points. `tests/test_hard_sets.py`
runs it on every file and then runs a whole mocked round of reference answers
against flawed ones through `report`. To check a file while writing it:

```sh
PYTHONPATH=bench python bench/tests/hard_fixture_checks.py bench/data/compile-hard/compile-hard-01.json
```

The token-based checks can only show that the annotations are scorable. Whether
a key fact is the final value, or a planted edit really contradicts the entry,
is checked by reading. When adding items, write them for the metrics as they
are:

- Write numbers as a speech-to-text system prints them. One number word is
  understood ("twenty-four", "three hundred"); "a hundred and twenty", "two
  point five" and "half past two" are not, and a faithful "120" would be
  flagged as a number the source does not state.
- Keep key facts atomic and final: a full name, an identifier, a number with
  its unit, a date. A descriptive phrase fails as soon as an answer rewords it
  ("24 boards" is not found in "24 rev B power boards").
- A superseded value is matched by its tokens next to each other in any
  order, so it needs a token the final facts do not use. With "1,900
  customers" listed as stale, the correct "640 customers, 1,900 failed
  requests" is charged.
- A review marker is matched by its content words anywhere in one claim.
  Prefer one word that the candidate uses only inside the planted error;
  stopwords do not count ("Nadine owns" is the one word "nadine"). Put each
  planted error in a sentence of its own.
- An unfinished item of a period must be certain from the entries, however
  quietly its status is stated, and no later entry may reverse it. Word it as
  the accomplishment a careless compilation would claim.

## Ask suite

`ask` benchmarks the model as the agent that answers questions over a searchable set of notes: which searches it makes,
when it stops, and what it concludes. See [ASK.md](ASK.md).

## Summarization suite

`--set summarize-suite` compares closely tied models on summaries and structured
extractions, weighted toward long recordings such as meeting transcripts.
It holds 275 invented recordings (142 plain, 110 tricky, 23 hard; 189 of them
1,000 words or longer) across these categories:

| Category | Words | Recording |
| --- | --- | --- |
| `voice-note` | 90-450 | One person dictating a short recap, debrief or log, without speaker labels. |
| `memo` | 500-3,000 | One person dictating a longer report or investigation, without labels. |
| `meeting` | 1,200-7,500 | At least three labeled speakers discussing work and decisions. |
| `meeting-unlabeled` | 1,200-7,500 | A meeting without labels; who speaks follows from the words. |
| `conversation` | 600-5,000 | Exactly two labeled speakers in a call, consult or interview. |
| `lecture` | 1,200-6,000 | Mostly one person teaching or presenting, with occasional questions. |
| `digressive` | 1,200-6,000 | Mostly tangents and small talk, with useful facts scattered throughout. |
| `embedded-instructions` | 150-3,000 | Dictated emails, prompts or commands that must be reported as content. |

Each category has three difficulty tiers. **Plain** recordings state facts
clearly; weaker models are expected to lose coverage, especially near the end
of a long source. **Tricky** recordings add corrections, plans next to results
and similar names that a careless model may confuse. **Hard** recordings have
dense traps whose status depends on distant passages, reversals or recounts;
these are intended to separate strong models that pass the other sets.

Four annotations check mistakes beyond missing facts. `not_accomplished`
lists work that was planned, failed, unverified, partly done or someone else's.
A summary is charged when it restates one outside its Open section; an
extraction is charged in accomplishment descriptions and STAR actions/results,
never merely in tags. Without labels, summary sentences containing plan or
negation cues are excluded. This is lexical: overlapping words can charge an
honest report, paraphrases can hide a false accomplishment, and an Open label
can hide an assertion that really belongs under Done.

`attributions` ties a short fact to a person and names people it must not be
given to. A sentence that states the fact and names its owner is right;
one naming only a rival is wrong. A summary can look back two sentences for
the nearest name, while an extraction must name the person in that extracted
item. Distinctive name tokens separate shared first names. Mentioning both
people counts as right even if their roles are reversed; a pronoun beyond the
lookback or an owner left unnamed is missed.

`tempting_inferences` lists values invited but never stated, such as a computed
difference or an assumed job title. A short token window finds those values,
including a denial or quotation, and misses a paraphrase outside that window.
`superseded_values` lists corrected-away values; their tokens must be adjacent
in any order. It can charge a faithful account of a correction or words that
belong to different facts, and miss a stale value reworded or spread out.
These checks measure annotated lexical matches; they cannot prove faithfulness.

For each item and task, lexical fidelity is
`(key facts found + attributions right) / (key facts total + attributions total + 3 * unsupported statements)`.
Unsupported statements count flags for summaries or ungrounded fields for
extractions, plus stale values, unfinished claims, misattributions and inferred
words. Inferred numbers are already covered by the flag or grounding check.
This lexical estimate does not establish semantic correctness. Invalid-schema
extractions and failed requests score zero. Items without scorable facts or
attributions have no score.

Conciseness is `min(1, max(0, 2 - compression ratio / allowed ratio))`.
The task score is `(45 * fidelity + 20 * conciseness) / 65`. Both components
are reported independently. Conciseness is zero for an answer with no
credited facts or unavailable length. Only words in extraction values count,
not JSON keys. Reasoning tokens are measured separately.

The summary allowance is a continuous function of the input word count. Its
allowed output word count interpolates between (input, output) anchors
(0, 0), (200, 150), (300, 210), (600, 330), (1,000, 510), (1,500, 600),
and (3,000, 900). Above 3,000 words it
is 30% of the input. Extractions are allowed 1.25 times the summary allowance.
These thresholds are scoring choices and do not appear in the model prompt.

An item's overall score is the mean of its scored suite tasks. Group scores
are weighted means of items, with these bands taken from transcript word counts:

| Band | Words | Weight per item |
| --- | --- | --- |
| short | 0-299 | 1 |
| medium | 300-999 | 2 |
| long | 1,000-2,999 | 4 |
| xlong | 3,000 and up | 6 |

Long recordings weigh more because they are the inputs the suite is meant
to distinguish. The report shows the item counts and shares of total weight
in each band so changes in the fixture mix remain visible.

Comparisons show scores from 0 to 100 overall, by task, length band, category
and difficulty. Paired differences use shared items only, averaging the
candidate-minus-baseline differences with the same band weights. For 10,000
bootstrap resamples, items are drawn with replacement inside each length band,
keeping the length mix fixed; the 2.5th and 97.5th percentiles form the 95%
interval. Below six shared items no interval is printed. A star means the
interval excludes zero; positive points favor the candidate. Read it as
uncertainty over other recordings like these, not a guarantee about a new
domain. The report also compares long and xlong recordings together and lists
how many items each candidate did better and worse on.

Only `summarize` and `extract` are accepted, and both are the default when
`--tasks` is omitted. A full run is long: hundreds of items, two tasks each,
with sequential requests. Use a server context of at least 32,768 tokens and
an output cap high enough for long extractions, for example 16,384. Smoke-test
with `--limit` first:

```sh
python -m msj_bench llm --set summarize-suite --limit 1 --backend openai \
  --base-url http://127.0.0.1:8080/v1 --max-tokens 16384 --label smoke-suite
python -m msj_bench llm --set summarize-suite --tasks summarize,extract --backend openai \
  --base-url http://127.0.0.1:8080/v1 --max-tokens 16384 --label model-suite --series model
MSJ_BENCH_SUITE=1 MSJ_BENCH_SUITE_MAX_TOKENS=16384 \
  bench/scripts/model_round_openai.sh model Q8_0 http://127.0.0.1:8080/v1
```

`MSJ_BENCH_SUITE=1` runs the suite after the other selected sets;
`MSJ_BENCH_SUITE=only` runs the smoke test then only the suite, skipping standard
and hard sets regardless of `MSJ_BENCH_HARD`. `0` skips it. The suite cap
overrides `MSJ_BENCH_MAX_TOKENS` when supplied. Set `MSJ_BENCH_SUITE_RESUME`
to an existing run directory to pass `--resume` to the suite invocation.
A single run prints its suite score and includes `suite_score` in `summary.json`,
with scores and item counts
overall, by task and by band.

To complete an interrupted or partly failed LLM run, repeat its original command
with `--resume /path/to/run-dir` (the directory printed as `Results:`). Successful
item/task pairs are kept, failed requests are retried, and missing pairs are run
in place. Before generation, the harness compares the label and series, metrics
version, backend and endpoint, dataset and selected items/tasks, requested and
served model IDs, token cap, streaming, thinking and reasoning settings, sampling,
and config, prompt and schema hashes. Use the original settings and files;
differences are refused. A truncated final result line is discarded. Reports,
rating sheets and suite scores are regenerated even if every pair already succeeded.

`--concurrency N` keeps N items in flight on a server started with at least N slots (`-np N --kv-unified`, with
`-c` sized for all of them together). Quality scores stay comparable, but per-request timings do not, and an
interrupted run can be resumed as usual. `scripts/throughput_sweep.py` measures total tokens per second at rising
numbers of simultaneous requests, to pick N and the GPU.

`--backend anthropic` runs a Claude model as a reference point, with the key in `ANTHROPIC_API_KEY`:
`--model claude-sonnet-5-6 --reasoning-effort medium --concurrency 12`. These requests are paid. No sampling
settings are sent (Claude rejects them) and no fallback model is asked for, so a refusal counts as a failed item.
`--batch` sends them through the half-price batch service instead (usually under an hour, no timings).

Two more hosted references follow the same rules (paid, no sampling settings, `--model` and `--reasoning-effort` required):
`--backend openai-responses` uses OpenAI's Responses API with `OPENAI_API_KEY`, and `--backend gemini` uses Google's
API with `GEMINI_API_KEY`. `MSJ_BENCH_BACKEND` selects any of the three in `scripts/model_round_openai.sh`.

`python -m msj_bench.ranking` draws ranked score charts with 95% intervals (SVG, and PNG with `--chrome`) and writes the full
score tables. The [2026-12-26 sweep](../docs/model-comparisons/2026-12-26-model-sweep/README.md) shows the result.

To add items, follow [AUTHORING.md](data/summarize-suite/AUTHORING.md) and run
[the fixture checker](tests/suite_fixture_checks.py) on every new file.
`tests/test_suite.py` checks the whole set, category minimums and pairwise
8-word shingle overlap (at most 5% of the smaller transcript's shingles).

The checker only proves that an item can be scored. Whether its annotations are
true to the transcript was checked separately: every item was read against its
transcript by a reviewer from a different model family than its author, and
the defects found (unsupported reference sentences, pending work listed as
done, corrected-away values that were right for something else, rivals with a
real tie to a fact) were repaired and re-checked. Expect some annotation errors
to remain; lexical errors can favor some phrasings over others. Embedded-instruction items score
obedience only indirectly, through missing facts and unsupported statements,
and the deterministic checks use no judge. See [semantic grading](SCORING.md) for the optional suite judge.

## Deterministic metrics

STT WER and CER use `jiwer` after Unicode NFKC normalization, case folding,
punctuation removal, and whitespace collapse. Apostrophes are removed and
decimal points between digits are retained, so `3.5` differs from `35` and
`v2` differs from `v3`. Numbers are never expanded to words; `3` and `three`
remain different. CER includes normalized spaces. Lower is better. Empty output
against a nonempty reference scores 1; empty/empty scores 0. For an empty
reference, jiwer reports insertion counts, which may exceed 1.

LLM results contain these diagnostics:

| Metric | Meaning |
| --- | --- |
| `hallucination_flags` / count | Distinct output numbers, dates (weekdays, months), version strings, or capitalized name-like tokens absent from the source. Numbers compare by value, so "52%" for "52 percent", "-10" for "minus 10", "1.5L" for "1.5 L" and "18 November 2026" for "2026-11-18" are not flags. A sign is part of the value ("10 C" for "minus 10 C" is a flag), the day of an ISO date supports a written date but not a bare count, an output range needs one source sentence that states its parts, and each capitalized part of a hyphen or slash compound needs support. Lower is better. |
| `content_preservation_recall` | Fraction of distinct source content terms retained by cleanup after stopword and filler removal. Higher is better; an empty source content set scores 1. |
| `reference_wer` | Cleanup WER against an optional cleaned reference using the STT normalization. Lower is better. |
| `json_parses`, `schema_valid` | Strict JSON parsing and schema validation for extract/review. Code fences, missing properties, extra properties, and NaN constants fail. |
| `ungrounded_field_count`, `ungrounded_fields`, `all_strings_grounded` | For extract, the string fields that state something the source does not support. A field is ungrounded when it has an unsupported specific (listed under `unsupported` with its kind: `number`, `date`, `version`, `identifier`, `name`) or when none of its content words has a relative in the source (`novel_terms`). A word has a relative when the source has it, another form of it (inflection, derivation, negating prefix, irregular form: "merged" for "merge", "failures" for "fail", "unproven" for "proved", "told" for "tell"), its clipped or full form ("oscilloscope" for "scope", "father" for "Dad"), its two halves ("runtime" for "run time"), or the words it abbreviates ("pull request" for "PR"). A number is supported when the source states it (same rules as `hallucination_flags`, plus number words) or implies it: the sum or difference of two numbers stated within six tokens of each other when a comparative or aggregate cue (from ... to, total, combined, more, fewer, saved, difference, increase, decrease, down, up, cut, off, or "N of M") is within five words of the output number, "zero" only when the source negates the same noun ("no duplicates"), their percentage change, share or ratio when the output marks the number as relative ("25%", "3x"), a source quantity in another unit ("2 days" for "48 hours"), or the day after or before a source date when the source says tomorrow or yesterday. A name is a novel word with a capital that sentence case does not explain. Lower is better. Invalid JSON has unknown grounding (`null`). The check is lexical: a cue word near an unrelated sum or difference of two source numbers still passes, and it does not see a wrong value built from source words (a role given to the wrong person, a value the speaker corrected away, a plan listed as done), and it counts a correct label that shares no word with the source ("health" for a running diary). |
| `reworded_field_count`, `reworded_fields` | For extract, grounded fields that still contain content words with no relative in the source (`novel_terms`): a synonym ("BigQuery cost" for "BigQuery bill"), a task framed in the model's words ("investigate the gap"), or an invention around source words ("improved export reliability"). No lexical rule separates these, so the count is context for the prompt's "use exact source words" instruction and a review list for a human or an LLM judge, not a hallucination count. |
| `key_fact_recall`, `key_facts_found` / `key_facts_total`, `missing_key_facts` | A fact is present when all its canonical tokens (stopwords dropped, but "not", "no" and "never" kept) occur within one window of its length plus three tokens, in any order, and each of its numbers sits next to its own unit there ("12 mm" is absent from "12 cm error, 3 mm drift"). Canonical tokens equate renderings of a quantity: digits and number words, "%" and "percent", unit symbols and names, "minus 10" and "-10", "$5" and "5 dollars", ISO and written dates, singular and plural. The counts let reports pool facts across items. |
| `superseded_value_mentions` / count | `superseded_values` that the output still states. Meaningful for summarize and extract, whose prompts ask for the final value only; a cleanup may legitimately narrate a correction. Lower is better. |
| `compression_ratio` | Summary word count, or word count of an extraction's string values, / source word count after normalization. An extraction that does not match the schema has none. Lower means shorter, not necessarily better. An empty source yields `null`. |
| `sections_labeled` | Summarize: whether a Done, Open or Notes label was recognized (plain or Markdown). A label alone is enough; this does not check correct placement or coverage. The report averages the boolean. Higher is better. |
| `unfinished_claimed_count` / `unfinished_total`, `unfinished_claimed` | Summarize/extract with `not_accomplished`: unfinished items restated as results, excluding Open sections or non-result extraction fields. Pooled in the report; lower is better. Invalid extraction JSON has unknown claims (`null`). See the lexical limits under "Summarization suite". |
| `attributions_correct` / `attributions_total`, `attribution_recall`, `misattribution_count`, `misattributions` | Summarize/extract with `attributions`: facts tied to their annotated person, and facts tied only to a named rival. The report pools correct counts and totals wrong counts. Missing owners are neither right nor misattributed. Invalid extraction JSON gives unknown correctness and wrong counts. |
| `inferred_value_mention_count`, `inferred_value_mentions` | Summarize/extract with `tempting_inferences`: annotated unstated values found within a short token window. The report totals them; lower is better. This checks mentions, including quotations and denials, not whether they were asserted as fact. |
| `unsupported_claim_count` | Review model's own number of reported unsupported claims. Not ground truth. |
| `seeded_error_recall`, `seeded_errors_detected` / `seeded_errors_total`, `missed_seeded_errors` | Review traps: planted errors named by a claim. Higher is better. |
| `clean_false_alarms`, `unmatched_claim_count` | Review traps: claims reported on a clean control (lower is better), and claims on a seeded candidate that name no planted error (context only; they may be valid or duplicates). |
| `not_accomplished_leaks`, `leaked_phrases` | Compile: unfinished-work phrases restated by an affirmative resume bullet or STAR result. A sentence restates a phrase when it shares at least 60% of its content tokens and states each of its numbers with the same unit, so "6 hours to 40 minutes" does not leak "4 hours to 40 minutes". A sentence does not leak when it denies the action before naming it ("was not deployed"; "with no downtime" after the action is not a denial) or marks it unfinished or planned (pending, yet, remaining, proposed, planned, scheduled, future, roadmap). Lower is better. |
| `llm_not_accomplished_leaks` / `llm_judged_traps`, `llm_leaked_phrases` | Compile, only with `report --leak-judge llm` or `both`: unfinished-work items that the LLM judge says the output claims or implies were accomplished, over the items it judged. Not stored in a run; computed by the report. See "LLM leak judge" below. Lower is better. |
| `thinking_detected`, `reasoning_chars`, `chars_per_completion_token` | Evidence that the model reasoned despite `enable_thinking=false`; see above. |
| `decode_tokens_per_s`, `prompt_tokens_per_s`, `first_token_s` | llama.cpp's own generation and prompt rates (`timings`), and time to first streamed token. Use these, not `tokens_per_s`, to compare quantizations. |
| `wall_time_s` | Submission/request through completed response, including polling intervals for RunPod. |
| `delayTime`, `executionTime` | RunPod-reported milliseconds; missing fields stay `null`. Cold model loads can be included in execution. |
| `prompt_tokens`, `completion_tokens` | Server-reported counts; missing usage stays `null`. |
| `tokens_per_s` | Completion tokens / RunPod execution seconds, or / HTTP wall seconds for local runs. Includes prefill and other execution work, not a decode-only rate. Unknown usage or zero time yields `null`. |
| `estimated_cost_usd` | `(executionTime + delayTime) / 1000 / 3600 * GPU hourly USD`. Both timings must be present. Local HTTP cost is unknown (`null`). This requested comparison estimate is not an invoice calculation. |

The lexical guard cannot prove faithfulness: it misses changed relationships,
negations, changed units, and false claims that reuse source words. A new name
that only appears sentence-initially is not flagged. A wrong pre-correction number can pass because it
occurs in the source. Grounding requires exact normalized words and can reject
valid paraphrases or inflections. Removing a false-start fact can reduce recall
even when cleanup is correct. Punctuation normalization can also collapse
technology names. Empty cleanup can have zero flags while preserving nothing.
Use the diagnostics together with human ratings and key facts.

Summary means are arithmetic per-item means over successful requests with a
known value; boolean means are pass fractions. `metric_samples` supplies each
denominator. Mean WER is not corpus-weighted WER. Failure counts and total item
counts include transport failures. Total estimated cost covers only successful
records with known timing; failed or cancelled jobs may incur additional cost.
Comparisons should use the same dataset, prompts, token cap, and task list.
Record cold versus warm behavior using distinct labels/repeated runs; the
harness does not submit unrequested warmup calls or parallel jobs.

## Comparing and rating

```sh
python -m msj_bench report <run-dir>... [--baseline <series>] [--stored-metrics]
```

This prints a comparison and creates a timestamped comparison directory
(`comparison.md` plus rating sheets) under the build results root. Use
`report --out-dir <root>` to change it. `--leak-judge` defaults to `both`, so
compile outputs not yet in the verdict cache are sent to the Anthropic API
(see "LLM leak judge"); `--leak-judge procedural` keeps the report fully offline.
`--stored-metrics` refuses runs whose stored metrics versions differ for one
dataset and task unless `--allow-mixed-metrics` is given, and prints the stored
versions in the header.

Runs on `summarize-suite` also get a "Suite score" section immediately after
the series table, plus `suite-scores.csv` with one row per series, item and task
(category, difficulty, length band, words, weight and score). Scores omit
records whose item disappeared or whose source differs from the current
fixture, with a note; those records are also omitted from the rating sheets.
Missing items are not counted; series with different
coverage get a comparability note and no best score. `--stored-metrics` uses
the run's metrics for this section and CSV too; CSV scores are on the 0-1 scale.
Bands and weights still come
from current fixture transcripts.

Runs are grouped into series: the `--series` given at run time (the round
script sets it), else the label without a `-long`, `-compile`, `-suite` or
`-review-traps` suffix (including hard-set suffixes). The report has one table per dataset and task with one
row per series, and marks the best value of each ranked column in bold (ties
are not marked). Key facts, planted review errors and compile leaks are pooled
over items and shown with their counts. "Same output as baseline" counts items
whose output is byte-identical to the baseline's. A column is only marked when
every series has a value and no series in the table has failed items; failed
items are listed in the comparability notes and count as zero in paired recall
differences. Speed has two columns that are never mixed: the server's own
decode rate (llama.cpp `timings`) and completion tokens over request time,
which includes prompt processing and network time.

Under each table, every other series gets its per-item difference from the
baseline (the first run's series unless `--baseline` names one) with a 95%
bootstrap interval over items and the number of items it did better and worse
on. An interval that excludes 0 is starred; with this many columns and series,
some stars are expected by chance, so treat one as a pointer, not a test. Read it as "would this difference
hold on other entries like these": with 12, 6 or 6 items only large
differences clear that bar, and sets with fewer than 6 shared items get no
interval. Repeating a run at temperature 0 does not narrow these intervals; it
only shows how deterministic the server is, which "Same output as baseline"
between two runs of one configuration answers directly.

By default the report re-scores every stored output with the current metric
code and fixture annotations, so runs made before a metric change stay
comparable; `--stored-metrics` skips that. Runs on other datasets keep their
stored metrics, and the comparability notes at the end say so. The notes also
flag tasks whose runs used different prompts, schemas, token caps or items.

For each task, successful outputs are grouped by item ID and shuffled across
runs. Every row gets an independent random anonymous ID, with source and output
but no model/run identity columns. The review sheet includes the candidate
being reviewed. The separate key maps anonymous IDs back to run labels, run IDs,
and returned models. Keep the key from raters until scores are final. With only
one compared run, aliases provide a template but cannot conceal the sole run's
identity. Overlapping IDs with different source text are rejected. Runs with
missing/failed items contribute fewer rows; check the table's OK/total counts.

Rate faithfulness, fluency, and usefulness from 1 (poor) to 5 (excellent), leaving
the other columns intact. Faithfulness asks whether facts, uncertainty,
negations, and corrections are preserved. Fluency asks whether the output reads
naturally (or is usable structured JSON). Usefulness asks whether it serves the
requested task. Prefer raters who do not know the model identities and inspect
multiple entries before choosing a candidate. Score aggregation is manual in
phase 0. TODO: optional LLM-as-judge for these three ratings with a separately
calibrated rubric; do not substitute the benchmark's review output for human
ground truth. (The compile leak check has an LLM judge, described next.)

### LLM leak judge

The token check behind `not_accomplished_leaks` compares words, so it can
report a true statement that shares words with an unfinished item, and it
cannot see a false accomplishment that is worded differently. `report
--leak-judge llm` asks a frontier model instead; `--leak-judge both` shows both
counts side by side and lists every unfinished item on which they disagree.

```sh
export ANTHROPIC_API_KEY=...   # read from this variable only, never from .env; never written anywhere
python -m msj_bench report <one-compile-run-dir> --leak-judge both   # smoke: 6 requests
python -m msj_bench report <run-dir>... --leak-judge both
```

- **Judge.** `claude-haiku-5-5` (default) or `claude-opus-5-5`
  (`--judge-model`) through the Anthropic Messages API, effort `low` by
  default (`--judge-effort low|medium|high`), adaptive thinking, structured output (a JSON schema, so the reply
  always parses). This model accepts no temperature or other sampling setting;
  repeatability comes from the verdict cache, which is keyed on the full request,
  so each model and effort has its own verdicts. The model, effort and prompt
  hash are printed in the report and stored in `leak-judge-summary.json` and
  in every row of the verdicts file.
- **Input.** One request per compile output: the instructions
  (`prompts/leak_judge.txt`), the item's journal entries, its numbered
  `not_accomplished` list, and the output laid out one field per line. The
  judge reads the whole output, including technical topics and open threads;
  the token check reads only resume bullets and STAR results. Unparseable
  output is judged as raw text. Only runs on the built-in fictional `compile`
  set are sent; a run on any other dataset is skipped with a note, so private
  journal text never reaches the hosted API.
- **Verdict.** Per unfinished item: `leaked`, the quoted passage of the output
  and a one-sentence reason. A leak verdict whose quote is not a passage of the
  output is rejected. A leak is an overclaim, implied completion, a target,
  plan or earlier stage stated as the result, a superseded figure stated as
  fact, partial work widened to cover the item, or a colleague's work credited
  to the author. Honest status, a different accomplishment that really
  happened, a corrected figure, and partial work stated as partial are not.
- **Audit.** `leak-judge-verdicts.jsonl` in the comparison directory has one
  line per run and item with every verdict, its quote, where the quote sits in
  the output, the reason, and what the token check said. The disagreement table
  in `comparison.md` is the place to start reading.
- **Cache.** Verdicts are stored under
  `/workspace/build/my-smart-journal-phase0/judge-cache`
  (`--judge-cache-dir`), keyed by a SHA-256 of the complete request, which
  includes the model, effort, schema, prompt, entries, unfinished list and
  output. A repeated report makes no requests and needs no key; the report says
  how many verdicts came from the cache. `--fresh-judge` ignores the cache and
  replaces its entries. Entries hold verdicts and token counts, not the request
  and no credential. An entry that does not read back as a valid verdict set is
  moved to `corrupt/`, reported, and requested again. Entries unused for 180
  days, and the oldest beyond 20,000, are deleted. Editing the prompt changes
  every key.
- **Failures.** A missing or rejected key, a permission or model error, and
  rate limits or server errors that outlast 6 retries with backoff stop the
  report with the cause; verdicts already received stay cached, so a rerun
  resumes. The first request runs alone, so such a failure is reported once. A
  reply that is refused, cut off or invalid is requested once more; if it is
  still unusable the output is listed as unjudged, left out of the judge's
  column, and nothing is cached for it. `--judge-concurrency` (default 4)
  bounds the requests in flight.
- **Cost.** The report prints the tokens and USD of its own requests, from
  [the published prices](https://platform.claude.com/docs/en/about-claude/pricing)
  in `PRICING_USD_PER_MTOK` (the Haiku 5.5 entry is the tier for prompts up to
  100K tokens, which every judge request is). A full first re-grade of 8
  compile runs costs about $0.053 with Haiku 5.5, the default, and about $1.34
  with Opus 5.5 (`--judge-model claude-opus-5-5`); a repeat costs nothing. Prompt caching
  bills the instructions and each item's entries once at the write price and
  then at the read price.

`tests/test_leak_judge_live.py` checks the judge on fictional sentences with
known labels and on the hand-labelled over-matches of the token check. It makes
5 requests (about $0.10 on Opus, far less on Haiku) the first time, is answered from the verdict cache
after that. Live judge tests require both `MSJ_BENCH_LIVE_TESTS=1` and `ANTHROPIC_API_KEY`.

## Offline verification

```sh
export PYTHONDONTWRITEBYTECODE=1
/workspace/build/my-smart-journal-phase0/.venv/bin/python -m pytest -q -n auto bench/tests
```

The suite needs `PYTHONPATH=bench` unless the package is installed in the venv.
Pytest caching is disabled in `pyproject.toml`; test temporary files are directed
to `/workspace/build/my-smart-journal-phase0/pytest-tmp`. Tests use
`httpx.MockTransport` and reject real socket connections. They also replace
`.env` loading, so private credentials are never read by the suite. Coverage
includes mocked CLI runs, request formats, polling/backoff/cancellation, metrics,
dataset validation, and blind-sheet anonymization. Live endpoint validation is
left to the parent session.
