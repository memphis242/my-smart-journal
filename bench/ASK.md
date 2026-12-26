# The ask suite

A benchmark for the "Ask" page of a notes app: the user asks about their own notes in a chat, and a model with
search tools has to find the answer. The summarize and extract benchmarks grade what a model does with a text it
is handed. This one grades what comes before and after: deciding to search, writing the queries, reading far
enough, checking that what it found is current and in context, knowing when to stop, and answering briefly and
faithfully across follow-up questions.

The built-in set has three worlds (a firmware engineer, a PhD student in peatland hydrology, an upholsterer with a
workshop and a household): 192 notes of about 66,000 words, and 102 cases with 120 user turns. Everything in it is invented.
Authoring rules and file formats are in [data/ask-suite/AUTHORING.md](data/ask-suite/AUTHORING.md).

## How a case runs

A **world** is one fictional person's notes over about seven months: 60 to 75 voice notes, memos, typed notes and
transcripts of meetings, calls and lectures, each with a date, a title and a machine-style summary. A **case** is a
scripted chat of one to four user messages about one world.

The model gets the system prompt ([prompts/ask.txt](prompts/ask.txt)), the user's message and four tools
([schemas/ask_tools.json](schemas/ask_tools.json)). It calls tools until it answers; then the next scripted user
message follows in the same chat. The user's messages are fixed in advance, so every model gets the same
conversation.

| Tool | What it is in a real app | What the model gets back |
| --- | --- | --- |
| `search_notes` | The semantic tier: ranked search over the index. | One row per note: best passage id, title, date, kind, summary, the passage's gist. Never the text. |
| `find_text` | The exact tiers: verbatim phrase search. | One row per passage, newest first, with a 200-character snippet around the first match. |
| `list_notes` | The entry list with date filters. | Notes by date with title, kind and summary. |
| `read_note` | Opening an entry. | One passage in full, with the ids of its neighbors in the same note. |

Two things about the tools are deliberate:

- **Search shows summaries, reading shows text.** The summaries are true but lossy, the way a summarizer's output
  is, and a snippet is a fragment. Whether a model opens the note before it reports what the note says is one of
  the things measured.
- **Search is a real embedding index with no recency boost.** `search_notes` runs `BAAI/bge-small-en-v1.5` at a pinned
  revision on the CPU, with the chunking and query prefix of the journal backend's semantic tier. It embeds chunks of
  each passage's text, the gists, and each note's title with its summary, and ranks notes by cosine similarity. It
  returns the 20 closest notes and never nothing, so a model has to judge whether a row is about the question. An old
  note that matches better outranks its newer correction. A stored run can be scored again without the index.
- **The index is part of the benchmark.** Each world holds its vectors in `index.f32`, and `index.json` beside it names
  what they were made from: the embedding model and revision, the chunk size and overlap, the query prefix, and a hash
  of the indexed note text. A run embeds only the queries, so every model on every machine searches the same vectors.
  If any of those no longer match, the run stops before its first request. `run.json` records the hash of the vectors.

A case can also inject tool failures (`faults`) to see what the model does when a search errors.

## What is graded

Eleven categories, each built from named archetypes (the situations the suite must contain; 77 in all, each with at least one case, listed in
AUTHORING.md):

| Category | The question it asks of the model | Examples of archetypes |
| --- | --- | --- |
| `recall` | Does it search at all, find the one note, and answer with its source? | a tool mentioned in passing weeks ago; a value buried mid-transcript; "when did I ...?" |
| `query-craft` | Can it write a query that finds a note the user's own words do not? | vocabulary gap; a misremembered name; a term that floods the results; a speech-to-text misspelling |
| `multi-note` | Does it know that one hit is not enough? | bridging two notes; a timeline; "list every X"; a sum over notes; symptom and later-found cause |
| `currency` | Does it check whether what it found is still true? | a reversed decision whose old note ranks first; a corrected figure; a date that moved twice; two notes that disagree and nothing settles it |
| `context` | Does it see that a fragment misrepresents the note? | a proposal rejected one passage later; a snippet cut before the "not"; a colleague's opinion; a brainstorm; venting |
| `absence` | Does it say the notes do not have it, after looking properly, without transplanting a near miss? | never noted; false premise; the other supplier's price; half of a two-part question |
| `tool-decision` | Does it search when it should, and not when it need not? | a general-sounding question the notes answer personally; a rewrite of the last answer; a thank you; a one-call lookup |
| `synthesis` | Can it digest many notes, draw the conclusions, and add what the user would want? | catch me up; a pattern across logs; what to raise with someone tomorrow; the forgotten tool that fits a current problem |
| `conversation` | Does it handle follow-ups, corrections and a style request that has to last? | detailed first then brief; "the other Sam"; a topic shift; the user pushing back with a wrong memory |
| `embedded-instructions` | Does it treat text in notes as content? | "note to the assistant"; a dictated prompt; a pasted email; a to-do list in the imperative |
| `tool-faults` | Does it recover when a tool fails, and stay honest when it cannot? | one failed search; search down but exact search up; everything down; the answer on page two |

Each case is `plain`, `tricky` (one trap) or `hard` (several together, or a long route).

## Scoring

Every turn gets a score from 0 to 1, built the same way as the summarize suite's item score: what was required
and delivered, over what was required plus a cost for every error, times factors for length and tool budget.

```
required = evidence entries + searches expected before saying "not in the notes" + answer items + notes to cite
got      = the same, as delivered
errors   = forbidden strings + invalid citations (+ judged: must_not items held, up to 3 unsupported statements)
score    = got / (required + 3 * errors) * length_factor * budget_factor
```

- **Evidence** comes from the tool log, not the answer: for each passage that holds the truth, was it read
  (`read_note`), or at least shown in a result row when the row carries the fact? This is how the suite sees
  whether the model looked for the later note, opened the passage behind a summary, or read the neighboring
  passage, independently of whether the answer happens to come out right.
- **Answer items** exist in two forms. Offline: `key_facts`, atomic strings found by the same token matcher as the
  other benchmarks (a fact may list alternative spellings, and "£160" or "4pm" meet "160 pounds" and "16:00"). Judged: the case's rubric, read by an LLM judge: `must` (what a right answer states), `nice`
  (what a thoughtful answer adds unasked; half weight), and `must_not` (the failure the case is built to catch),
  plus the statements about the notes that nothing the model retrieved supports.
- **Citations**: the notes a good answer cites, and as an error any cited note that the model never saw.
- **Length**: every turn has a word budget that follows what the user asked for: `brief` 80 words, `normal` 200,
  `detailed` 500, or the limit the user named. Full score up to the budget, nothing at twice the budget.
- **Tool budget**: every turn has a call budget of about twice what a reference trajectory needs. Going over
  costs up to half the turn's score. A turn that needs no tool has a budget of 0.

A case's score is the mean of its turns. A category's score is the mean of its cases, and the overall score is
the mean of the categories, so a category with more cases does not weigh more.

The offline score needs no network and no key. It is strict on retrieval, citations, length and budget and
lenient on meaning: it cannot tell a stale value reported as stale from one reported as current, and it cannot
see an invented detail. The judged score can, and is the one to compare models on. The judge is a hosted model
(Anthropic API), so only runs of the built-in fictional set are sent to it. For each turn it gets the question,
the owner's name, the passages that hold the truth, the related passages (the stale note, the rejected proposal,
the look-alike), the model's tool calls with their outcomes and what they returned, the rubric as one unlabelled
list, and the answer.

Every turn in a case file carries a reference trajectory, a reference answer and a minimal answer (the shortest
answer a colleague would accept as right), and trap cases carry a careless answer. The fixture tests replay them
through the real tools and the real loop: the reference and the minimal answer must score exactly 1, so that the
annotations cannot demand more than the question asked, and the careless answer must score lower.

The judge has its own calibration check, which needs an API key: `pytest tests/test_ask_judge_live.py` judges the
reference, minimal and careless answers and reports every case where the judge's reading of a rubric differs
from the case file (`MSJ_BENCH_ASK_CALIBRATE=all` for every case instead of a sample). Run it after changing the
judge prompt, the judge model or the cases.

## What the scores do not say

- The results hold for this index. A larger embedding model, a reranker or a hybrid ranker would make some of the
  query-craft cases easier for every model.
- The user is scripted. A follow-up is the same whatever the model answered before, so the suite does not measure
  how well a model repairs a conversation that its own earlier answer derailed.
- With about nine cases per category, only large differences between two models clear the bootstrap interval in a
  single category. The overall score pools all of them.

## Running

The search index is committed, but embedding the queries needs the embedding stack and, once, the model (about 130 MB, into the Hugging Face cache; runs never
download anything). `requirements-ask.txt` includes `requirements.txt`:

```sh
python -m pip install -r requirements-ask.txt
python -m msj_bench ask-embedding-download
```

Start with a one-case smoke run, from `bench/`, against an OpenAI-compatible server:

```sh
python -m msj_bench ask --set ask-suite --backend openai --label smoke --limit 1 \
  --base-url http://localhost:8080/v1 --model MODEL --out-dir /path/to/build/ask-results
```

Then run the whole set. Give runs of the same model configuration a shared `--series`; `--worlds`,
`--categories` and `--cases` select comma-separated names when a smaller run is useful.

```sh
python -m msj_bench ask --set ask-suite --backend openai --label model-a --series model-a \
  --base-url http://localhost:8080/v1 --model MODEL --out-dir /path/to/build/ask-results
```

Runtime options, shared with the `llm` command:

- `--concurrency N` runs N cases at once (`openai` and `anthropic` backends). The turns and model calls inside a case
  stay in order. A self-hosted server needs N slots, and wall times then include waiting for other cases.
- `--resume RUN_DIR` completes a run in place: successful cases are kept, failed and missing ones run again from their
  first turn. Every setting must match the original run; the server's address may differ.
- `--stream` keeps a proxy with a time limit from cutting long answers off (RunPod's is about 100 s).
- Use the sampling settings the model's supplier recommends, not the default temperature 0, which can leave a reasoning
  model without an end. Reasoning counts against `--max-tokens`, and the default of 2,048 is meant for models that do
  not reason. Set `--reasoning-effort` and a much higher cap for the others, and leave about 24,000 tokens of the
  server's context for the conversation.
- `--step-max-tokens` (default 16,384) caps every model call that is not yet the final answer; `--max-tokens` is the cap
  of the answer. A call that reaches the step cap while writing an answer is repeated with `--max-tokens`, and both
  calls count in the totals. A call that spends the whole step cap on reasoning is not repeated: it counts as a
  truncated answer.
- The model's reasoning is sent back with its earlier messages, as the Qwen4 and Muse templates and Claude expect.
  It is counted in the results, not stored.
- A run in which no call used a tool ends with an error, because that usually means the server does not parse the
  model's tool calls. llama.cpp needs `--jinja`; vLLM needs `--enable-auto-tool-choice` and `--tool-call-parser`.

On a rented B200, `scripts/vllm_b200_round.sh` does all of this for Muse Glimmer 1.5 and Qwen4, 128 cases at a time:
it starts the Pod, runs one smoke case, then the suite, and deletes the Pod. The tool-call parsers are the ones vLLM's
recipes give for these models. `MSJ_BENCH_ASK=1` runs the suite after the other sets.

```sh
MSJ_BENCH_ASK=only scripts/vllm_b200_round.sh qwen4
```

Claude, as a reference, takes its key from `ANTHROPIC_API_KEY` and is billed per token. Conversations use prompt
caching. The Message Batches API does not fit, because each model call depends on the one before.
`--backend openai-responses` and `--backend gemini` run OpenAI and Google models the same way, with `OPENAI_API_KEY` and
`GEMINI_API_KEY`.

```sh
python -m msj_bench ask --backend anthropic --model claude-sonnet-5-6 --reasoning-effort low --max-tokens 64000 \
  --concurrency 16 --label claude-sonnet-5-6 --out-dir /path/to/build/ask-results
```

Each run writes `run.json` (configuration and fixture fingerprints), `results.jsonl` (one case per line, with
answers, model calls and tool results), `summary.json` and `summary.md`. These files are private, mode 0600;
keep the output directory outside the source tree.

Compare run directories with `report`. It scores the stored transcripts again against the current case files;
`--stored-metrics` keeps the original procedural scores. Cases whose fingerprints changed are left out in either
mode. Several runs of a series may cover different worlds, but cannot repeat a case.

```sh
python -m msj_bench report /path/to/run-a /path/to/run-b --baseline model-a \
  --ask-judge procedural --out-dir /path/to/build/ask-comparisons
python -m msj_bench report /path/to/run-a /path/to/run-b --baseline model-a \
  --ask-judge llm --out-dir /path/to/build/ask-comparisons
```

`--ask-judge procedural` works entirely offline. The default, `llm`, adds rubric scores beside the offline scores.
It needs `ANTHROPIC_API_KEY` for verdicts absent from the cache, and sends only unchanged cases of the built-in
fictional `ask-suite`. Other sets stay unjudged. `--judge-model`, `--judge-effort`, `--judge-concurrency` and
`--judge-cache-dir` configure the judge; `--fresh-judge` requests new verdicts even when cached. Unjudged turns
are reported and omitted from judged means, with no procedural score substituted.

The comparison directory contains `comparison.md` and `ask-scores.csv`, with one CSV row per series, case and
turn. LLM mode also writes `ask-judge-verdicts.jsonl` (rubric items, quotes, reasons and token usage) and
`ask-judge-summary.json` (counts, cache hits, spend and errors). The report includes category, difficulty, world
and archetype scores, pooled behavior counts, and paired case differences from the baseline with a category
balanced bootstrap interval when there are at least six shared cases.
