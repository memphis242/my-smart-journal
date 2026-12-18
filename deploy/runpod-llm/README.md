# RunPod LLM worker and its CD

Our own RunPod Serverless worker for the journal's LLM tasks: the official
[llama.cpp](https://github.com/ggml-org/llama.cpp) CUDA server image plus a small Python handler, and a
continuous-deployment pipeline that builds it and points the RunPod endpoints at it. It replaces a
third-party Hub image so llama.cpp and the model can be bumped from a pull request.

| Path | What it is |
|---|---|
| `Dockerfile` | Base `ghcr.io/ggml-org/llama.cpp:server-cuda12-<build>@sha256:<digest>`, Python venv, handler |
| `worker/main.py` | Entrypoint: starts llama-server, waits until healthy, then serves RunPod jobs |
| `worker/server.py` | Environment to llama-server command line; readiness wait |
| `worker/handler.py` | Job handler: proxies OpenAI-style requests to llama-server |
| `requirements.in`, `requirements.txt` | Direct and fully hash-pinned Python dependencies (Python 3.12, linux) |
| `endpoint.toml` | Single source of truth for both endpoints: model, env, GPU pools, volume, scaling |
| `endpoint.py` | Validates `endpoint.toml` and renders or applies the RunPod REST v2 update |
| `check_worker.py` | Post-deploy checks: the answering worker reports the deployed image tag and the exact model; benchmark results match exactly |
| `tests/` | Unit tests; run by `scripts/check.sh --only runpod-llm` and in CI |
| `../../.github/workflows/runpod-llm-cd.yml` | The pipeline |

## Request and response contract

The backend (`backend/src/msj/providers.py`) and the benchmark (`bench/msj_bench/runpod_client.py`)
depend on this exact shape; it matches the previous Hub worker.

Job input: `{"openai_route": "/v1/chat/completions", "openai_input": {...}}`. Routes: `/v1/chat/completions`,
`/v1/completions`, `/v1/models`. `openai_input` is sent to llama-server as the JSON body, with
`openai_input["extra_body"]` merged into the top level (OpenAI SDK semantics, how `chat_template_kwargs`
reaches the chat template). The SDK-only keys `extra_headers`, `extra_query` and `timeout` are dropped.
The legacy `{"messages": [...]}` and `{"prompt": "..."}` forms still work, using the server's first model.

Job output: a non-streamed result is the server's JSON object, so the job `output` is a **one-element list**.
A streamed request yields `"data: <json>\n\n"` strings and a final `"data: [DONE]"`. A failure is
`{"error": "<message>"}` (bad route, llama-server HTTP error with its message, unreachable, timeout).
A `/v1/models` result also carries the extra top-level field `msj_image_tag` (from the `MSJ_IMAGE_TAG` env the deploy sets), which `check_worker.py` uses to tell a new worker from a stale one.
The response `model` is whatever llama-server reports: `<LLAMA_ARG_HF_REPO>:<LLAMA_HF_QUANT>` unless
`LLAMA_ARG_ALIAS` is set. The backend's `expect_model` must match it.

## Worker environment

llama-server reads its own `LLAMA_ARG_*` variables (for example `LLAMA_ARG_HF_REPO`, `LLAMA_ARG_CTX_SIZE`,
`LLAMA_ARG_OVERRIDE_TENSOR`, `LLAMA_ARG_N_CPU_MOE`; see the llama.cpp server README). The worker adds:

- `LLAMA_HF_QUANT`: joined to `LLAMA_ARG_HF_REPO` as `repo:quant` (a `.gguf` name is used as `LLAMA_ARG_HF_FILE`).
- `LLAMA_SERVER_CMD_ARGS`: extra flags, shell-quoted; must not contain `--host` or `--port`.
- `MAX_CONCURRENCY` (default 8), `LLAMA_STARTUP_TIMEOUT_S` (1800), `LLAMA_REQUEST_TIMEOUT_S` (600),
  `LLAMA_FAIL_DELAY_S` (20: a fatal startup error keeps the container up this long so it reaches the log).

If llama-server exits later, the worker exits so RunPod replaces it. RunPod model caching
(`LLAMA_CACHED_MODEL`) is not supported; the model downloads into `LLAMA_CACHE` on the network volume.

## Changing the model, quantization or GPU pools

Edit `endpoint.toml` (for example `LLAMA_HF_QUANT`, `LLAMA_ARG_HF_REPO`, `[gpu].pools`) and merge to main.
The pipeline renders it into the endpoint update. Only fields present in the file are sent, so anything left out
keeps its current value, except `[env]`, `[gpu].pools` and the CUDA constraint, which RunPod replaces wholesale
(a variable or pool set in the console but missing from the file is removed). Only `[workers]` can differ per
role (`[role.staging.workers]`); the model and env are shared so staging proves what production runs.

**The VPS config must change in lockstep.** The backend rejects any worker whose reported model is not exactly
`expect_model` in `deploy/config.production.toml`. When the deployed model changes, update that file's
`expect_model` values (and the VPS's `/etc/msj/config.toml`) in the same change. A unit test
(`tests/test_lockstep.py`, part of `scripts/check.sh --only runpod-llm` and CI) fails when
`endpoint.py --role production --print-expected-model` differs from the `expect_model` values.

Preview locally, without touching anything:

```sh
python3 deploy/runpod-llm/endpoint.py --validate-only
python3 deploy/runpod-llm/endpoint.py --role production --endpoint-id <id> --image-tag <tag>   # dry run
```

`--apply` needs `RUNPOD_API_KEY` in the environment. It first checks that a `ghcr.io` image is anonymously
pullable (unless `[image].registry` is set), reads the live endpoint (GET), prints the live-vs-rendered
differences with secret-looking env values masked, refuses to raise `workers.max` from 0 unless
`--allow-unpause` is given, then sends the PATCH. Errors name the HTTP status, the endpoint id and the provider's
code/title/detail; the key and unlisted response fields are never printed. `[env]` rejects secret-looking names
and values (`hf_`, `rpa_`, `sk-`) and credential flags (`--hf-token`, `--api-key`) unless the value is a RunPod
secret reference (`{{ RUNPOD_SECRET_<name> }}`), because this repository is public.

## Deploy, smoke and rollback

The workflow deploys `repo:<llama tag>-<sha7>@sha256:<digest>`. After the staging update, `check_worker.py`
submits a `/v1/models` job and retries until the answering worker reports the deployed tag (so a worker started
before the update cannot pass) and exactly the expected model; the benchmark smoke (`--limit 1 --tasks
cleanup,extract,review`) then runs and every record must report that exact model.

To roll back, run the workflow manually (Actions, RunPod LLM CD, Run workflow) with `image-ref` set to a
known-good `ghcr.io/<owner>/msj-runpod-llm:<tag>@sha256:<digest>`. The build is skipped; staging, the smoke and
the production approval still run. Pull requests build the image without pushing and without secrets.

## Bumping llama.cpp

1. Pick a release tag `bNNNNN` and check the image exists (no auth needed beyond GHCR's anonymous token):
   `server-cuda12-bNNNNN` must appear in the tag list and `curl -sI` on its manifest must return 200.
   Note the multi-arch index digest from the `docker-content-digest` header (request with
   `Accept: application/vnd.oci.image.index.v1+json`).
2. Edit the `FROM` line in `Dockerfile` to `ghcr.io/ggml-org/llama.cpp:server-cuda12-bNNNNN@sha256:<digest>`.
   Dependabot proposes the same change weekly.
3. Open a PR; after merge to main the pipeline builds `<bNNNNN>-<short sha>`, updates staging, smoke tests it,
   and waits for approval to promote to production.

The CUDA 12 image needs driver CUDA >= 12.8, matching the endpoints' `min_cuda_version`.

## Python dependencies

`requirements.txt` is generated; do not edit it by hand:

```sh
uv pip compile --python-version 3.12 --python-platform x86_64-unknown-linux-gnu \
  --generate-hashes --no-header -o requirements.txt requirements.in
```

`scripts/check.sh --only audit` runs `pip-audit` over it.

## Local checks

```sh
scripts/check.sh --only runpod-llm        # ruff, mypy, endpoint validation, unit tests
podman build -t msj-runpod-llm:local deploy/runpod-llm   # or docker build; needs no GPU
```

The image also runs on a CPU-only machine for a functional check: set `LLAMA_ARG_HF_REPO` to a small GGUF
(for example `unsloth/gemma-3-270m-it-GGUF`), `LLAMA_HF_QUANT=Q4_K_M`, `LLAMA_ARG_N_GPU_LAYERS=0`, and run
the container with `--rp_serve_api` to exercise the RunPod job path locally.

## One-time setup

See "One-time setup" in [docs/phase0-runpod.md](../../docs/phase0-runpod.md#cd-for-the-llm-worker).
