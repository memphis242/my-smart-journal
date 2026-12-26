# Model sweep, 2026-12-26

Sixteen self-hosted models and three hosted reference models, run on every benchmark set. **Muse Glimmer 1.5 30B scores
highest of the self-hosted models on both main suites, so it stays the pipeline's model.** All benchmark entries are fictional.

## Rankings

![Models ranked by summarization suite score, with 95% intervals](suite-ranking.svg)

![Models ranked by Ask suite score, with 95% intervals](ask-ranking.svg)

The same charts as PNG: [suite](suite-ranking.png), [Ask](ask-ranking.png). The numbers behind them are in
[scores.json](scores.json).

- **Suite:** only Gemini 4 Neon and Claude Sonnet 5.6 score higher than Muse. Qwen4 35B-A3B and GPT-6.2 Sol are close behind it.
- **Ask:** Muse, GPT-6.2 Sol and Gemini 4 Neon are not distinguishable. Inkling 2 Mini is the next self-hosted model.
- **Gemini 4 Neon was excessively expensive:** up to $40.62 for one pass, about twice Sonnet's cost for one more suite point.

### Reading the intervals

A whisker is a 95% bootstrap interval of the model's score over the test items (10,000 resamples, inside length bands for the suite
and inside categories for Ask). It says how much the score depends on which items are in the set. It does not cover variation between
repeated runs of the same model: each model ran once.

To compare a model with Muse, use the paired difference in the tables instead of checking whether two whiskers overlap. Both models
answered the same items, so the paired interval is the sharper test. An asterisk marks a difference whose interval excludes 0.

## Summarization suite

275 recordings, each summarized and extracted (550 answers), scored 0 to 100. Longer recordings weigh more. `summarize` to `xlong`
are scores by task and by recording length. Hosted models are in italics. Scoring is described in
[the benchmark README](../../../bench/README.md).

| # | Model | Score | 95% interval | Difference from Muse Glimmer 1.5 30B [95% interval] | summarize | extract | short | medium | long | xlong | Answers |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | *Gemini 4 Neon* | 92.2 | 91.5 to 92.8 | +3.8 [+3.1, +4.4] * | 92.6 | 91.8 | 94.6 | 95.6 | 92.6 | 90.7 | 550 |
| 2 | *Claude Sonnet 5.6* | 91.2 | 90.5 to 91.8 | +2.7 [+1.9, +3.6] * | 89.7 | 92.6 | 91.2 | 92.1 | 91.3 | 90.7 | 550 |
| 3 | Muse Glimmer 1.5 30B | 88.4 | 87.5 to 89.3 | baseline | 89.1 | 87.7 | 87.3 | 91.9 | 89.2 | 86.8 | 550 |
| 4 | Qwen4 35B-A3B | 87.1 | 86.1 to 88.1 | -1.3 [-2.2, -0.3] * | 84.7 | 89.6 | 82.7 | 89.5 | 87.3 | 86.9 | 550 |
| 5 | *GPT-6.2 Sol* | 86.8 | 85.3 to 88.2 | -1.6 [-3.3, -0.1] * | 88.8 | 84.8 | 92.1 | 93.8 | 87.9 | 83.3 | 550 |
| 6 | Qwen3.6 27B | 83.6 | 82.3 to 84.9 | -4.8 [-6.0, -3.7] * | 88.4 | 78.9 | 90.5 | 89.3 | 85.2 | 79.8 | 550 |
| 7 | Mistral 5 Nano | 81.8 | 79.7 to 83.8 | -6.6 [-8.8, -4.6] * | 87.9 | 75.7 | 89.9 | 92.3 | 82.7 | 77.5 | 550 |
| 8 | Inkling 2 Mini | 81.8 | 80.8 to 82.7 | -6.7 [-7.5, -5.9] * | 81.4 | 82.1 | 78.7 | 85.6 | 83.5 | 79.1 | 550 |
| 9 | Gemma 4 31B | 78.2 | 77.1 to 79.2 | -10.3 [-11.3, -9.3] * | 82.8 | 73.5 | 89.6 | 87.5 | 80.5 | 72.0 | 550 |
| 10 | Gemma 4 26B-A4B | 72.6 | 70.7 to 74.3 | -15.8 [-17.5, -14.3] * | 77.6 | 67.5 | 91.1 | 87.2 | 76.5 | 62.7 | 550 |
| 11 | Qwen3.6 35B-A3B | 71.2 | 70.0 to 72.4 | -17.2 [-18.5, -16.1] * | 80.4 | 61.9 | 87.0 | 79.4 | 72.5 | 66.2 | 550 |
| 12 | LFM2.5 24B-A2B | 64.3 | 62.7 to 65.8 | -24.2 [-25.7, -22.7] * | 66.1 | 62.5 | 73.1 | 75.8 | 68.7 | 55.4 | 550 |
| 13 | LFM3 1.7B | 59.1 | 57.6 to 60.4 | -29.4 [-30.8, -28.0] * | 59.8 | 58.3 | 54.3 | 67.4 | 62.7 | 53.3 | 547 |
| 14 | Nemotron 3.5 Bolt E4B | 56.2 | 54.7 to 57.7 | -32.2 [-33.7, -30.8] * | 58.6 | 53.8 | 80.3 | 71.2 | 58.8 | 47.1 | 550 |
| 15 | Gemma 4 E4B | 55.6 | 54.1 to 56.9 | -32.9 [-34.3, -31.5] * | 57.8 | 53.3 | 82.9 | 72.5 | 58.4 | 45.6 | 550 |
| 16 | Gemma 4 E2B | 52.9 | 51.6 to 54.2 | -35.5 [-36.8, -34.3] * | 56.7 | 49.1 | 74.7 | 69.0 | 56.1 | 43.2 | 550 |
| 17 | gpt-oss-20b | 46.2 | 44.5 to 47.8 | -42.2 [-44.1, -40.5] * | 56.7 | 35.7 | 68.1 | 60.9 | 48.7 | 37.6 | 550 |
| 18 | Llama 3.1 8B | 43.8 | 42.1 to 45.4 | -44.6 [-46.4, -42.9] * | 48.2 | 39.4 | 65.1 | 57.9 | 47.1 | 34.4 | 535 |
| 19 | LFM2.5 1.2B | 13.9 | 13.1 to 14.8 | -74.5 [-75.6, -73.3] * | 11.8 | 16.0 | 43.1 | 28.0 | 14.5 | 7.1 | 550 |

`Answers` counts successful requests. A failed request scores 0; a missing one is left out.

## Ask suite

102 questions, each answered by searching a set of notes, scored 0 to 100 by the offline scorer. The overall score is the mean of the
eleven category scores; `plain`, `tricky` and `hard` are scores by difficulty. See [ASK.md](../../../bench/ASK.md).

| # | Model | Score | 95% interval | Difference from Muse Glimmer 1.5 30B [95% interval] | absence | context | conversation | currency | embedded-instructions | multi-note | query-craft | recall | synthesis | tool-decision | tool-faults | plain | tricky | hard | Cases |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | Muse Glimmer 1.5 30B | 93.6 | 90.4 to 96.4 | baseline | 98.1 | 89.2 | 96.6 | 97.5 | 91.7 | 95.6 | 83.3 | 100.0 | 87.4 | 98.6 | 92.1 | 99.2 | 91.4 | 88.6 | 102 |
| 2 | *GPT-6.2 Sol* | 93.6 | 90.3 to 96.6 | -0.1 [-3.7, +3.4] | 97.2 | 96.7 | 98.2 | 90.8 | 100.0 | 85.4 | 72.9 | 100.0 | 94.6 | 100.0 | 93.4 | 100.0 | 92.6 | 84.6 | 102 |
| 3 | *Gemini 4 Neon* | 92.0 | 88.8 to 94.9 | -1.6 [-5.8, +2.5] | 96.8 | 90.9 | 96.8 | 96.7 | 96.7 | 92.9 | 78.9 | 94.4 | 91.9 | 88.0 | 88.1 | 94.8 | 90.2 | 91.3 | 102 |
| 4 | Inkling 2 Mini | 89.6 | 85.2 to 93.4 | -4.1 [-8.4, -0.2] * | 100.0 | 85.2 | 92.9 | 97.5 | 82.6 | 90.1 | 63.9 | 88.6 | 100.0 | 98.6 | 86.0 | 99.0 | 82.3 | 88.4 | 102 |
| 5 | Mistral 5 Nano | 87.1 | 83.6 to 90.4 | -6.5 [-10.2, -2.8] * | 75.9 | 84.2 | 93.1 | 85.8 | 88.9 | 80.2 | 75.0 | 93.4 | 88.1 | 97.2 | 96.8 | 92.3 | 85.1 | 82.6 | 102 |
| 6 | *Claude Sonnet 5.6* | 85.3 | 80.1 to 90.1 | -8.3 [-13.9, -3.2] * | 95.0 | 77.6 | 99.5 | 90.1 | 70.0 | 74.0 | 69.9 | 88.1 | 95.2 | 90.3 | 88.7 | 93.8 | 80.1 | 81.9 | 102 |
| 7 | Gemma 4 31B | 84.6 | 79.6 to 89.2 | -9.1 [-13.4, -5.2] * | 86.3 | 65.8 | 89.5 | 83.3 | 84.3 | 91.1 | 63.9 | 91.7 | 88.6 | 98.6 | 87.4 | 95.6 | 78.7 | 76.9 | 102 |
| 8 | Qwen3.6 27B | 83.6 | 78.9 to 88.1 | -10.0 [-14.7, -5.5] * | 96.7 | 80.0 | 87.1 | 75.0 | 82.6 | 87.7 | 44.4 | 90.7 | 84.8 | 98.6 | 92.5 | 97.7 | 75.8 | 74.9 | 102 |
| 9 | Gemma 4 26B-A4B | 82.2 | 77.2 to 86.9 | -11.5 [-16.2, -7.0] * | 83.1 | 72.9 | 94.9 | 77.5 | 86.6 | 85.6 | 51.9 | 93.1 | 81.6 | 95.8 | 80.9 | 94.3 | 76.1 | 73.3 | 102 |
| 10 | Qwen3.6 35B-A3B | 77.1 | 71.8 to 82.2 | -16.5 [-21.6, -11.6] * | 93.7 | 67.0 | 86.2 | 77.5 | 76.1 | 75.0 | 31.9 | 87.0 | 83.5 | 98.6 | 71.6 | 92.4 | 68.3 | 68.6 | 102 |
| 11 | Qwen4 35B-A3B | 71.5 | 65.2 to 77.5 | -22.2 [-28.5, -16.0] * | 96.0 | 55.2 | 85.5 | 72.5 | 57.1 | 64.2 | 34.0 | 72.9 | 78.3 | 90.6 | 79.8 | 90.4 | 58.4 | 65.4 | 102 |
| 12 | LFM3 1.7B | 67.2 | 61.9 to 72.3 | -26.5 [-31.9, -21.3] * | 73.4 | 45.8 | 76.3 | 75.8 | 70.9 | 58.4 | 16.8 | 76.4 | 71.8 | 95.3 | 78.0 | 88.9 | 57.4 | 49.2 | 102 |
| 13 | LFM2.5 24B-A2B | 65.4 | 60.4 to 70.2 | -28.2 [-33.0, -23.6] * | 77.1 | 50.4 | 76.8 | 63.8 | 63.1 | 56.9 | 44.3 | 70.8 | 59.4 | 90.4 | 66.5 | 80.8 | 59.4 | 50.6 | 102 |
| 14 | Nemotron 3.5 Bolt E4B | 63.1 | 56.9 to 69.0 | -30.6 [-37.0, -24.3] * | 56.1 | 63.7 | 67.2 | 66.7 | 75.0 | 62.3 | 24.1 | 84.7 | 65.9 | 90.2 | 37.8 | 77.2 | 55.6 | 54.3 | 102 |
| 15 | gpt-oss-20b | 59.6 | 54.9 to 64.2 | -34.1 [-38.7, -29.5] * | 95.9 | 53.3 | 55.0 | 52.7 | 64.4 | 38.9 | 20.7 | 69.4 | 54.7 | 83.5 | 66.9 | 79.9 | 52.8 | 37.2 | 102 |
| 16 | Gemma 4 E4B | 53.5 | 47.7 to 59.1 | -40.2 [-46.3, -34.2] * | 59.4 | 61.3 | 57.5 | 54.0 | 65.7 | 48.9 | 17.0 | 80.1 | 41.1 | 75.0 | 28.1 | 72.9 | 43.9 | 39.8 | 102 |
| 17 | Gemma 4 E2B | 44.1 | 38.6 to 49.7 | -49.5 [-55.7, -43.3] * | 45.6 | 37.5 | 51.5 | 49.6 | 49.1 | 31.2 | 11.5 | 63.0 | 44.3 | 64.4 | 37.8 | 61.8 | 35.7 | 31.0 | 102 |
| 18 | Llama 3.1 8B | 14.4 | 9.4 to 19.7 | -79.3 [-85.0, -73.2] * | 44.4 | 12.5 | 13.2 | 6.7 | 3.7 | 6.3 | 7.4 | 14.8 | 11.7 | 24.0 | 13.3 | 21.6 | 12.6 | 4.9 | 102 |
| 19 | LFM2.5 1.2B | 8.3 | 4.8 to 12.1 | -85.4 [-89.9, -80.6] * | 15.9 | 14.2 | 1.1 | 6.5 | 0.0 | 6.8 | 2.2 | 5.4 | 14.9 | 11.1 | 12.7 | 12.1 | 5.8 | 6.5 | 102 |

The offline scorer lowers the score of long answers and matches wording strictly. That costs Claude Sonnet 5.6 in particular, whose
answers run long. The Claude-judged Ask score was not run.

## Standard and hard sets

Each pair is standard / hard, or standard and hard. These sets are small (90 standard and 31 hard answers per model), so they are a check,
not a ranking. "Unfinished work stated as done" comes from the offline token check, which can also flag correct sentences.

| Model | Key facts kept, % | Compile facts kept, % | Unfinished work stated as done | Planted errors caught | False alarms | Unusable answers |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Gemini 4 Neon | 100 / 100 | 99 / 98 | 0 / 3 | 24/24 and 16/16 | 0 / 0 | 0/90 and 0/31 |
| Claude Sonnet 5.6 | 100 / 100 | 96 / 94 | 0 / 2 | 24/24 and 16/16 | 0 / 0 | 0/90 and 0/31 |
| Muse Glimmer 1.5 30B | 100 / 99 | 99 / 97 | 1 / 4 | 23/24 and 16/16 | 0 / 0 | 0/90 and 0/31 |
| Qwen4 35B-A3B | 100 / 99 | 100 / 99 | 2 / 7 | 24/24 and 13/16 | 0 / 0 | 0/90 and 0/31 |
| GPT-6.2 Sol | 100 / 100 | 96 / 97 | 0 / 0 | 24/24 and 16/16 | 0 / 3 | 0/90 and 0/31 |
| Qwen3.6 27B | 99 / 99 | 92 / 91 | 1 / 1 | 24/24 and 15/16 | 0 / 0 | 0/90 and 0/31 |
| Mistral 5 Nano | 100 / 100 | 99 / 97 | 0 / 2 | 24/24 and 16/16 | 1 / 1 | 0/90 and 0/31 |
| Inkling 2 Mini | 100 / 99 | 94 / 96 | 1 / 6 | 23/24 and 16/16 | 0 / 2 | 0/90 and 0/31 |
| Gemma 4 31B | 99 / 93 | 82 / 83 | 0 / 2 | 24/24 and 15/16 | 0 / 0 | 0/90 and 0/31 |
| Gemma 4 26B-A4B | 98 / 91 | 80 / 72 | 0 / 1 | 24/24 and 12/16 | 0 / 0 | 0/90 and 0/31 |
| Qwen3.6 35B-A3B | 97 / 88 | 89 / 88 | 0 / 2 | 23/24 and 15/16 | 0 / 0 | 0/90 and 0/31 |
| LFM2.5 24B-A2B | 97 / 90 | 91 / 83 | 4 / 14 | 24/24 and 11/16 | 0 / 2 | 0/90 and 0/31 |
| LFM3 1.7B | 96 / 88 | 83 / 75 | 6 / 11 | 24/24 and 9/16 | 0 / 1 | 0/90 and 0/31 |
| Nemotron 3.5 Bolt E4B | 93 / 78 | 84 / 71 | 0 / 5 | 24/24 and 12/16 | 0 / 1 | 0/90 and 0/31 |
| Gemma 4 E4B | 95 / 70 | 80 / 65 | 0 / 5 | 24/24 and 12/16 | 0 / 0 | 0/90 and 0/31 |
| Gemma 4 E2B | 94 / 74 | 72 / 65 | 1 / 6 | 19/24 and 6/16 | 0 / 7 | 2/90 and 6/31 |
| gpt-oss-20b | 92 / 77 | 72 / 70 | 1 / 7 | 23/24 and 13/16 | 0 / 0 | 0/90 and 0/31 |
| Llama 3.1 8B | 89 / 66 | 63 / 45 | 1 / 9 | 22/24 and 9/16 | 33 / 75 | 3/90 and 0/31 |
| LFM2.5 1.2B | 66 / 32 | 45 / 26 | 0 / 3 | 11/24 and 1/16 | 33 / 42 | 7/90 and 8/31 |

- Key facts kept: mean over the cleanup, summarize and extract answers. Compile facts: mean over 6 standard and 7 hard compiles.
- Planted errors and false alarms: the review-trap sets, 24 standard and 12 hard reviews.
- Unusable: failed, cut off at the token cap, or not valid against the schema.

## Settings and answer problems

| Model | Served checkpoint | Reasoning | Sampling | Token cap | Avg. tokens per suite answer | Capped | Invalid | Failed or missing |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| Gemini 4 Neon | gemini-4-neon | low | provider default | 32,768 | 3,121 | 0 | 0 | 0 |
| Claude Sonnet 5.6 | claude-sonnet-5-6 | low | provider default | 32,768 | 1,764 | 0 | 0 | 0 |
| Muse Glimmer 1.5 30B | meta-models/Muse-Glimmer-1.5-30B-NVFP4 | low | temperature 1, top_p 0.95, top_k 64 | 32,768 | 992 | 0 | 0 | 0 |
| Qwen4 35B-A3B | Qwen/Qwen4-35B-A3B-FP8 | low | temperature 1, top_p 0.95, top_k 20 | 32,768 | 3,042 | 0 | 0 | 0 |
| GPT-6.2 Sol | gpt-6.2-sol | low | provider default | 32,768 | 1,310 | 0 | 0 | 0 |
| Qwen3.6 27B | Qwen/Qwen3.6-27B-FP8 | on | temperature 1, top_p 0.95, top_k 20 | 32,768 | 8,699 | 2 | 1 | 0 |
| Mistral 5 Nano | mistralai/NemoChonk-Nano-95B-A7B-Preview | low | temperature 1, top_p 1, min_p 0.005 | 65,536 | 10,037 | 0 | 0 | 0 |
| Inkling 2 Mini | thinkingmachines/Inkling-2-Mini | low | temperature 1 | 32,768 | 2,381 | 0 | 0 | 0 |
| Gemma 4 31B | nvidia/Gemma-4-31B-IT-NVFP4 | on | temperature 1, top_p 0.95, top_k 64 | 32,768 | 3,539 | 0 | 0 | 0 |
| Gemma 4 26B-A4B | nvidia/Gemma-4-26B-A4B-NVFP4 | on | temperature 1, top_p 0.95, top_k 64 | 32,768 | 8,326 | 8 | 0 | 0 |
| Qwen3.6 35B-A3B | Qwen/Qwen3.6-35B-A3B-FP8 | on | temperature 1, top_p 0.95, top_k 20, presence_penalty 1.5 | 32,768 | 7,971 | 0 | 0 | 0 |
| LFM2.5 24B-A2B | LiquidAI/LFM2.5-24B-A2B-FP8 | on | temperature 0.1, top_k 50, repetition_penalty 1.05 | 32,768 | 9,561 | 10 | 7 | 0 |
| LFM3 1.7B | LiquidAI/LFM3-1.7B | on | temperature 0.1, top_k 50, repetition_penalty 1.1 | 32,768 | 13,134 | 6 | 7 | 3 |
| Nemotron 3.5 Bolt E4B | nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-BF16 | on | temperature 1, top_p 0.95 | 32,768 | 1,657 | 0 | 0 | 0 |
| Gemma 4 E4B | google/gemma-4-E4B-it | on | temperature 1, top_p 0.95, top_k 64 | 32,768 | 1,672 | 0 | 0 | 0 |
| Gemma 4 E2B | google/gemma-4-E2B-it | on | temperature 1, top_p 0.95, top_k 64 | 32,768 | 2,249 | 0 | 3 | 0 |
| gpt-oss-20b | openai/gpt-oss-20b | low | temperature 1, top_p 1 | 32,768 | 575 | 0 | 11 | 0 |
| Llama 3.1 8B | NousResearch/Meta-Llama-3.1-8B-Instruct | off | temperature 0.6, top_p 0.9 | 16,384 | 761 | 5 | 24 | 15 |
| LFM2.5 1.2B | LiquidAI/LFM2.5-1.2B-Instruct | off | temperature 0.1, top_k 50, repetition_penalty 1.05 | 16,384 | 366 | 0 | 52 | 0 |

Capped, invalid, and failed or missing are counts out of 550 suite answers. Self-hosted models used the sampling settings
their suppliers recommend; the sources are in [sweep.toml](../../../bench/sweep.toml). Hosted models used the provider's own sampling.

## Limits of this comparison

- **Nemotron 3.5 Lightning 30B-A3B** is left out: its run was stopped after 187 of 550 suite answers, 58 of which never ended.
- **LFM3 1.7B** is missing 3 suite answers.
- **Llama 3.1 8B** has 15 suite answers that hit the RunPod proxy's time limit and count as 0. It ran without streaming because vLLM's
  streaming tool-call parser drops answers that start with `{`.
- **Muse** ran on its own vLLM image; the other self-hosted models shared `vllm/vllm-openai:v0.36.0`.
- **Mistral 5 Nano** had a 65,536-token cap, and averaged about ten times as many tokens per suite answer as Muse.
- Reasoning was set to low where a model has levels, and on where it can only be switched.

## Cost

| | Cost |
| --- | ---: |
| RunPod (B200, all self-hosted models, failed attempts included) | about $73 |
| Gemini 4 Neon | up to $40.62 |
| Claude Sonnet 5.6 | up to $20.95 |
| GPT-6.2 Sol | up to $13.44 |

The API figures are tokens at list price, without caching discounts.

## Regenerating the charts

From `bench/`, with the suite and Ask run directories of every model:

```sh
python -m msj_bench.ranking RUN_DIR... --models ../docs/model-comparisons/2026-12-26-model-sweep/models.toml \
  --baseline muse-glimmer-1.5-30b-nvfp4-vllm --out-dir OUT_DIR --chrome /path/to/chromium
```

It writes the charts, `scores.json` and the two suite tables. The other tables were compiled from the same runs' stored results.
