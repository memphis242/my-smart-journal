# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A private, single-user journal: text and voice entries go through speech-to-text, LLM cleanup,
fact-checking review, summarization and structured extraction, then tiered search and periodic
compilation into resume/interview material. Inference runs on self-controlled hardware (local
CPU or RunPod Serverless GPUs), never a hosted LLM API. The tech stack and inference routing are
summarized in `README.md` ("Tech stack", "Inference"); each component has its own README with
details.

## Components

- `backend/` - Python 3.14 FastAPI service (`msj` CLI, package `backend/src/msj`). The contract
  for every client is `docs/api-v1-contract.md`.
- `web/` - Preact + TypeScript + Vite PWA (pnpm). Has a mock mode with an in-browser API fake.
- `android/` - Kotlin/Compose thin client. `core/` is plain JVM (API client, outbox state
  machine, reconciler); `app/` is Android (Keystore token, Room outbox, WorkManager uploader).
- `bench/` - model benchmark harness (separate Python project).
- `deploy/` - VPS provisioning: cloud-init, Caddy, systemd units/timers, restic backups.
  Runbook in `docs/deploy/RUNBOOK.md`.

## Commands

Everything generated (venv, caches, coverage, logs, build output) goes outside the source tree,
under `MSJ_BUILD_DIR` (default `/workspace/build/my-smart-journal-<branch>` when
`/workspace/build` exists). Keep it that way; only `web/node_modules` lives in the checkout.

```sh
scripts/check.sh --setup          # build backend venv from hashed backend/requirements/dev.txt
scripts/check.sh                  # all backend gates in parallel
scripts/check.sh --web            # plus web gates; --e2e adds Playwright; --offline skips audits
scripts/check.sh --only tests,mypy   # selected gates; --list prints names
scripts/lock.sh                   # re-lock backend deps (uv.lock + requirements/*.txt)
```

Gates: ruff, format, mypy, basedpyright, deptry, lock, scripts (shellcheck/actionlint), audit,
tests, integration, web-typecheck, web-lint, web-test, web-build, web-audit, web-e2e. CI
(`.github/workflows/ci.yml`) runs the same script with `--only`.

Single backend test (with `$MSJ_BUILD_DIR/.venv/bin` on `PATH`, from `backend/`, and
`PYTHONDONTWRITEBYTECODE=1`):

```sh
pytest tests/test_search.py::test_name
pytest -m integration tests/integration   # real msj serve/worker subprocesses; excluded by default
```

pytest runs with `filterwarnings = error` (any warning, including unclosed SQLite connections,
fails) and `--strict-markers`. Hypothesis profile via `HYPOTHESIS_PROFILE=dev|ci`.

Web (from `web/`): `pnpm dev` (proxies `/api` to `127.0.0.1:18765`), `pnpm dev:mock`,
`pnpm typecheck`, `pnpm lint`, `pnpm test`, `pnpm e2e`, `pnpm e2e:real`. Single test:
`pnpm vitest run <file>` or `pnpm playwright test <spec> --project=desktop`. E2E fails on any
console error, including CSP violations (served with the backend's real security headers).

Android (from `android/`, with `JAVA_HOME=/usr/lib/jvm/java-25-openjdk`,
`ANDROID_HOME=/workspace/Android/Sdk`): `scripts/check.sh` (ktlint, JVM + Robolectric tests,
lint as errors, strict release build), `scripts/e2e.sh` (emulator journeys against a real
backend), `./gradlew :app:assembleDebug`.

Running the backend locally:

```sh
msj migrate && msj create-token
MSJ_INSECURE_COOKIES=1 msj serve --host 127.0.0.1 --port 18765
msj worker        # separate process; or `msj run-batch` for one immediate pass
```

Config: `MSJ_*` env vars override the TOML at `MSJ_CONFIG_FILE` (see
`backend/config.example.toml`). `RUNPOD_API_KEY`/`OPENAI_API_KEY` come only from the
environment. Use `provider = "fake"` routes for offline development.

## Backend architecture

- **Storage**: SQLite (WAL, foreign keys, numbered startup migrations) in `MSJ_DATA_DIR`; audio
  is content-addressed by SHA-256. Artifacts are append-only: every source revision and model
  output is kept with its model and prompt hash; corrections link via `superseded_by`.
- **Job pipeline**: versioned jobs with leases (crashed workers' jobs are reclaimed) and bounded
  exponential retries. Order: transcribe -> cleanup -> cleanup review session -> summarize and
  extract (each with its own review session). `msj worker` runs batches every
  `batch_interval_s`; batches drain in dependency *waves*, grouping jobs by provider/endpoint/
  model so model switching happens per wave, not per entry. A batch snapshots entry/revision
  pairs; new work waits for the next pass.
- **Review sessions**: the `tasks.review` route fact-checks a candidate; unsupported claims spawn
  a `revise` job back on the producer's route, up to `[review].max_turns` (1-3), then the entry is
  marked `needs_attention`. The producer route and review policy are snapshotted per revision,
  so config changes don't alter in-flight sessions.
- **Providers** (`providers.py`): RunPod `/run` + status polling (OpenAI passthrough for
  llama.cpp, base64 audio for faster-whisper), OpenAI-compatible, and fake. `expect_model` must
  match the worker-reported model. Graceful SIGTERM cancels the in-flight RunPod job and requeues
  without consuming an attempt.
- **Search**: NDJSON stream across four deterministic tiers plus a local semantic tier
  (sentence-transformers embeddings on CPU).
- **Auth**: bearer token (HMAC digest keyed by `token.secret` in the data dir) or a session
  cookie from `POST /api/v1/session`; cookie-authenticated writes need `X-MSJ-CSRF: 1`.
- **Privacy**: journal text, review claims and upstream provider messages never go into logs or
  job errors; provider errors keep status, endpoint id and machine code only. Preserve this.

## Conventions

- Dependencies are pinned with hashes; change them through `scripts/lock.sh`, not by hand.
  Dependabot holds TypeScript at 6.x until typescript-eslint supports 7.
- Before full RunPod or benchmark runs, do a one-item smoke run first
  (e.g. `python -m msj_bench llm --set synthetic --limit 1 ...`).
- Before benchmarking a model, look up the settings its supplier recommends (model card and
  `generation_config.json`): sampling (temperature, top_p, top_k, penalties), reasoning mode and chat
  template. Use them for the run and say where they came from. The harness defaults to temperature 0,
  which some models are not meant to run at.
- The repo is public: no endpoint secrets, personal data or real journal text in commits.
