#!/usr/bin/env bash
# One model configuration against an OpenAI-compatible server (llama-server on a Pod): smoke-test one
# item, then run every synthetic set. The API key is read from OPENAI_API_KEY and is never printed or
# written to results.
#
# Usage: OPENAI_API_KEY=... bench/scripts/model_round_openai.sh <series> <expected-model-substring> <base-url>
#   series    name of this configuration in the comparison report, e.g. gemma-4-26b-a4b-q8_0
#   expected  substring of the model id the server lists at /v1/models, e.g. Q8_0 (checked before any generation)
#   base-url  server URL including /v1, e.g. https://<pod-id>-8080.proxy.runpod.net/v1
# Environment: MSJ_BENCH_STREAM=1 streams responses (use it if the proxy returns HTTP 524 on long generations);
#   REASONING_EFFORT=on|low|medium|high|xhigh (on = enable_thinking=true) sends that effort level instead of enable_thinking=false (for models
#   that cannot disable thinking); raise MSJ_BENCH_MAX_TOKENS since reasoning consumes the output budget.
#   MSJ_BENCH_SAMPLING is passed verbatim as extra arguments, e.g. "--temperature 1.0 --top-p 0.95 --top-k 64" (default: greedy).
#   MSJ_BENCH_PYTHON and MSJ_BENCH_OUT override the interpreter and the results root.
set -euo pipefail
if [[ $# -ne 3 ]]; then
  echo "Usage: OPENAI_API_KEY=... $0 <series> <expected-model-substring> <base-url-including-/v1>" >&2
  exit 2
fi
series="$1"; expect="$2"; base_url="$3"
if [[ -z "${OPENAI_API_KEY:-}" ]]; then
  echo "Error: OPENAI_API_KEY is not set; export the key llama-server was started with (--api-key)." >&2
  exit 2
fi
py="${MSJ_BENCH_PYTHON:-/workspace/build/my-smart-journal-phase0/.venv/bin/python}"
out="${MSJ_BENCH_OUT:-/workspace/build/my-smart-journal-phase0/results}"
bench="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$bench${PYTHONPATH:+:$PYTHONPATH}"
extra=()
if [[ "${MSJ_BENCH_STREAM:-0}" == "1" ]]; then extra+=(--stream); fi
if [[ -n "${REASONING_EFFORT:-}" ]]; then extra+=(--reasoning-effort "$REASONING_EFFORT"); fi
if [[ -n "${MSJ_BENCH_MAX_TOKENS:-}" ]]; then extra+=(--max-tokens "$MSJ_BENCH_MAX_TOKENS"); fi
if [[ -n "${MSJ_BENCH_SAMPLING:-}" ]]; then
  read -r -a sampling_args <<< "$MSJ_BENCH_SAMPLING"
  extra+=("${sampling_args[@]}")
fi

run() {
  "$py" -m msj_bench llm --backend openai --base-url "$base_url" --expect-model "$expect" \
    --out-dir "$out" "${extra[@]}" "$@"
}

# The smoke run covers free text and schema-constrained output; any failure (wrong model, auth,
# reasoning output, unsupported schema) stops here, before the full sets.
run --set synthetic --limit 1 --tasks cleanup,extract --label "smoke-$series" --series "smoke-$series"
echo "smoke ok: $series"

failed=()
run --set synthetic --tasks cleanup,summarize,extract,review --label "$series" --series "$series" || failed+=("synthetic")
run --set synthetic-long --tasks summarize,extract --label "$series-long" --series "$series" || failed+=("synthetic-long")
run --set compile --tasks compile --label "$series-compile" --series "$series" || failed+=("compile")
run --set review-traps --tasks review --label "$series-review-traps" --series "$series" || failed+=("review-traps")
if [[ ${#failed[@]} -gt 0 ]]; then
  echo "Error: runs with failed items or requests: ${failed[*]}. See the messages above and each run's results.jsonl under $out." >&2
  exit 1
fi
echo "round complete: $series (results under $out)"
