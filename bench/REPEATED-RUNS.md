# Repeated benchmark runs

The benchmark runner uses five independent repetitions for each model configuration by default. Each repetition runs a one-item smoke test, then a three-item acceptance sample, before the full standard, hard, summarization, and Ask sets. These checks issue inference requests. Keep the benchmark checkout and model settings fixed while a comparison is in progress.

## Local inference host

Start the inference server separately and load the intended model before running the benchmark. The runner does not install models, configure an inference host, or switch the served model. Use one invocation and one state directory per served model configuration. The OpenAI-compatible server must support the requested model, streaming, structured output through prompting, and tool calls. Install the benchmark requirements and Ask embedding model as described in [README.md](README.md) and [ASK.md](ASK.md).

```sh
cd bench
export MSJ_BENCH_PYTHON=/path/to/benchmark-venv/bin/python
export MSJ_LOCAL_API_KEY='your-local-server-key'  # omit for an unauthenticated local server
scripts/local_sweep.py --model muse --base-url http://127.0.0.1:8000/v1 \
  --state /workspace/build/my-smart-journal-bench/muse
```

Use the actual server endpoint if it runs on another machine. The default URL is `http://127.0.0.1:8000/v1`. `--model` selects sampling and reasoning settings from [sweep.toml](sweep.toml). If the server advertises a different model ID or uses a different quantization, supply `--model-id ID --series UNIQUE_NAME` so the run identifies the requested configuration. The runner checks the model list before generation and sends that model ID. Set `--expect-model SUBSTRING` only if the advertised model ID needs a different verification string.

`--concurrency` defaults to 1 and should fit the server's available slots. The manifest's output limits require enough context for the input as well as the response. Override them with `--max-tokens` and `--ask-max-tokens` when appropriate. `--repetitions N` changes the number of passes, but the five-round composite requires exactly five. The manifest sampling settings are specific to its model configurations, so verify their suitability after changing the checkpoint or server.

Each successful repetition has its own attempt directory under `--state`. A completed round with failed item responses is retained, and its failure count is recorded in state. This prevents rerunning a model until it has a lucky round. An aborted or incomplete round stops the model run with its log path. Re-run the same command to skip completed repetitions and retry the incomplete repetition in a new attempt directory. The state retains previous attempts. Changing the model configuration, endpoint, concurrency, or benchmark inputs requires a new state directory. A lock prevents two runners using the same state directory concurrently.

## DeepInfra

The `deepinfra` profile uses the [DeepInfra OpenAI-compatible endpoint](https://docs.deepinfra.com/chat/overview). It requires a DeepInfra key and the provider's actual model ID. Check its model catalog, supported parameters, context and output-token limits, and price before making a request. Many hosted models have different output caps and parameter support from the local checkpoint. This profile does not perform account setup or fund an account.

```sh
export DEEPINFRA_API_KEY='your-deepinfra-key'
scripts/local_sweep.py --profile deepinfra --model muse \
  --model-id PROVIDER_MODEL_ID --series unique-hosted-configuration \
  --max-tokens 16384 --ask-max-tokens 16384 \
  --state /workspace/build/my-smart-journal-bench/deepinfra-example
```

This command incurs API charges for smoke, acceptance, and benchmark requests. The 16,384 caps above are examples, not guaranteed limits for a particular model. Smoke and acceptance failures stop the run before the full benchmark. The runner warns when a smoke response lacks token usage, which can prevent inference-efficiency scoring. DeepInfra credentials are sent only to its official endpoint and are not recorded in state or passed to the local server.

## Collect and score completed runs

Once all five repetitions have succeeded for each model, collect only their full summarization and Ask runs. Smoke, acceptance, standard, hard, and unsuccessful attempts are excluded.

```sh
scripts/collect_repetitions.py /workspace/build/my-smart-journal-bench/muse
# Add the output of the collector for each model to the composite command.
python -m msj_bench.composite --out-dir /workspace/build/my-smart-journal-bench/report \
  $(scripts/collect_repetitions.py /workspace/build/my-smart-journal-bench/muse) \
  $(scripts/collect_repetitions.py /workspace/build/my-smart-journal-bench/qwen4)
```

The judge-free result is a diagnostic. Add `--judge` when ready to use the paid frontier judge, with its required credentials configured. Check the composite command's `--help` for judge and cache options. The model-comparison report expects all five repetitions of both suites per series.

## RunPod sweep

`scripts/model_sweep.py plan` estimates five full repetitions per model and starts no Pod. `scripts/model_sweep.py run --state DIR` starts a paid Pod, switches models, and stores one result root for each repetition. Both accept `--repetitions N`. Re-running the same command skips successful repetitions. A failed repetition is retried in a new attempt directory and earlier successful repetitions are preserved. The state contains the output directory for each completed attempt. Existing single-run sweep state cannot be reused for the repeated format.

Collect a completed RunPod sweep with the same `collect_repetitions.py` command. The B200 time estimates in the manifest describe a single pass under its particular measured conditions. Actual elapsed time, particularly on a local inference host, depends on model loading, prompt processing, output lengths, and concurrency.
