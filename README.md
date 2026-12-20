# my-smart-journal

A private journal (work, school, life) with speech-to-text, LLM cleanup/summarization,
structured extraction, tiered search, and periodic compilation into resume and
interview-prep material. Inference runs on self-controlled hardware: local CPU or
on-demand rented GPUs (RunPod Serverless).

## Why

Journal entries are private, so they never go to a hosted AI service. Every model runs on
hardware under the owner's control: a local machine, or GPUs rented by the second on RunPod
Serverless. The models are open-weight and pinned, so outputs
are reproducible and every stored result records the model and prompt that produced it.

## How it works

1. **Capture.** Write or record an entry from the web app (installable, works offline) or the
   Android app. Offline entries queue on the device and upload when the server is reachable.
2. **Process.** A background worker transcribes audio, cleans up the text, then summarizes it
   and extracts structured facts. A second model pass fact-checks each output against the
   source and asks for corrections, up to three rounds; anything still unsupported is flagged
   for attention rather than silently kept.
3. **Search.** Results stream in as they are found, from exact and keyword matches through to
   semantic (meaning-based) matches.
4. **Compile.** Gather entries over a period into resume and interview-prep material, or export
   them.

Nothing is overwritten: original text, transcripts and every model output stay available.

## Server

The [backend](backend/README.md) runs as two processes: `msj serve` (the HTTP API) and
`msj worker` (processing). See the [API contract](docs/api-v1-contract.md) and the
[deployment runbook](docs/deploy/RUNBOOK.md).

## Tech stack

| Part | Stack |
|---|---|
| [Backend](backend/README.md) | Python 3.14, FastAPI/Starlette on uvicorn, SQLite (WAL), `uv` lock with hashed pip exports |
| [Web](web/README.md) | Preact, TypeScript, Vite, pnpm; Vitest and Playwright; installable PWA |
| [Android](android/README.md) | Kotlin, Jetpack Compose, OkHttp, Room, WorkManager, kotlinx.serialization; Gradle (Kotlin DSL) |
| [Benchmarks](bench/README.md) | Python harness that compares speech-to-text and language models on local CPU and RunPod |
| [Deployment](deploy/README.md) | VPS via cloud-init, Caddy (TLS, reverse proxy), systemd units and timers, restic backups |

## Inference

Each task is routed separately in the backend's TOML config (`[tasks.<name>]`) to a provider:
`runpod` (RunPod Serverless), `openai` (any OpenAI-compatible server, such as a local
llama.cpp), or `fake` (deterministic, for tests). Production
([config.production.toml](deploy/config.production.toml)) uses:

| Task | Engine | Model | Runs on |
|---|---|---|---|
| Transcribe | RunPod `worker-faster_whisper` | Whisper large-v3-turbo | RunPod GPU (16-24 GB pools) |
| Cleanup, review, summarize, extract, compile | llama.cpp RunPod worker, OpenAI-compatible chat | `unsloth/Qwen4-35B-A3B-GGUF` `UD-Q4_K_XL`, 16k context, thinking off | RunPod GPU (32-48 GB pools, about 12 GB host RAM) |
| Semantic search embeddings | sentence-transformers | `BAAI/bge-small-en-v1.5` (pinned revision) | CPU on the VPS |

`expect_model` pins the model name each worker must report; a mismatch fails the job.
Rented GPUs start on demand, so the first job after an idle period waits a few minutes for a
worker to start; the worker processes entries in batches to make that wait count. To run
everything locally instead, point the tasks at a local OpenAI-compatible server.
