# my-smart-journal

A private journal (work, school, life) with speech-to-text, LLM cleanup/summarization,
structured extraction, tiered search, and periodic compilation into resume and
interview-prep material. The VPS queues entries for nightly CPU inference on a home
workstation over NetBird. Explicit on-demand batches use DeepInfra.

## Privacy

**Run batch sends the entire eligible queue to DeepInfra**, including audio,
text and compilation inputs. Nightly failures never trigger cloud inference.
Embeddings stay on the VPS. RunPod is reserved for synthetic benchmarks.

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

[Production configuration](deploy/config.production.toml) uses two sets of routes.

| Task | Nightly at home | On demand via DeepInfra |
|---|---|---|
| Transcription | whisper.cpp large-v3-turbo | openai/whisper-large-v3-turbo |
| Cleanup, review, revision, summary, extraction and compilation | llama.cpp Muse Glimmer 1.5 30B UD-Q4_K_XL | meta-models/Muse-Glimmer-1.5-30B |
| Embeddings | BAAI/bge-small-en-v1.5 on VPS CPU | Same VPS CPU |

See the [Fedora first deployment guide](deploy/home/README.md) for the
nightly timer and manual home runs. The [DeepInfra setup guide](docs/deploy/DEEPINFRA.md)
covers account creation, billing, API keys, test requests and custom deployments.
