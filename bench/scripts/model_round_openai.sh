#!/usr/bin/env bash
# One model configuration against an OpenAI-compatible server (llama-server on a Pod): smoke-test one
# item, then run every synthetic set (and the hard sets on request). The API key is read from
# OPENAI_API_KEY and is never printed or written to results.
#
# Usage: OPENAI_API_KEY=... bench/scripts/model_round_openai.sh <series> <expected-model-substring> <base-url>
#   series    name of this configuration in the comparison report, e.g. gemma-4-26b-a4b-q8_0
#   expected  substring of the model id the server lists at /v1/models, e.g. Q8_0 (checked before any generation)
#   base-url  server URL including /v1, e.g. https://<pod-id>-8080.proxy.runpod.net/v1
# Environment: MSJ_BENCH_STREAM=1 streams responses (use it if the proxy returns HTTP 524 on long generations);
#   REASONING_EFFORT=on|low|medium|high|xhigh (on = enable_thinking=true) sends that effort level instead of enable_thinking=false (for models
#   that cannot disable thinking); raise MSJ_BENCH_MAX_TOKENS since reasoning consumes the output budget.
#   MSJ_BENCH_TEMPLATE_KWARGS=0 sends the effort level without chat_template_kwargs, which vLLM refuses with Mistral's tokenizer.
#   MSJ_BENCH_SAMPLING is passed verbatim as extra arguments, e.g. "--temperature 1.0 --top-p 0.95 --top-k 64" (default: greedy).
#   MSJ_BENCH_HARD=1 also runs the hard sets (synthetic-hard, synthetic-long-hard, compile-hard, review-traps-hard);
#   MSJ_BENCH_HARD=only runs the smoke test and then only the hard sets. Their entries and periods are several times
#   longer, so they take their own output cap from MSJ_BENCH_HARD_MAX_TOKENS when it is set (else the cap of the
#   standard sets); the server context must hold the longest prompt plus that cap (see "Hard sets" in the README).
#   MSJ_BENCH_SUITE=1 also runs summarize-suite; only runs smoke then just the suite, regardless of MSJ_BENCH_HARD.
#   MSJ_BENCH_SUITE_MAX_TOKENS overrides its output cap (see "Summarization suite" in the README).
#   MSJ_BENCH_SUITE_RESUME resumes the summarize-suite run in the given run directory, retrying failed requests.
#   MSJ_BENCH_ASK=1 also runs the Ask suite (see ASK.md); only runs an Ask smoke case and then just the Ask suite,
#   regardless of MSJ_BENCH_HARD and MSJ_BENCH_SUITE. The server must parse the model's tool calls, and the interpreter
#   needs requirements-ask.txt and the embedding model. MSJ_BENCH_ASK_MAX_TOKENS sets the output cap of the final answer
#   (else MSJ_BENCH_MAX_TOKENS, else [ask].max_tokens); prompts grow to about 24,000 tokens beside it.
#   Calls before the answer are capped by [ask].step_max_tokens in config.toml.
#   MSJ_BENCH_ASK_SMOKE_OPTIONAL=1 continues after a failed Ask smoke case, for a model that may answer without using tools.
#   MSJ_BENCH_ASK_RESUME resumes the Ask run in the given run directory, running failed and missing cases.
#   MSJ_BENCH_CONCURRENCY=N keeps N items in flight in every set (the smoke test stays at one); the server needs N slots.
#   MSJ_BENCH_MODEL names the requested model, for servers that check it (vLLM).
#   MSJ_BENCH_JSON_MODE=prompt writes schemas into the prompts, validates the answers and sends invalid ones back,
#   instead of having the server enforce the format; use it with vLLM. See "One round on a B200 (vLLM)" in the README.
#   MSJ_BENCH_BACKEND=anthropic|openai-responses|gemini runs a hosted reference model instead (paid; needs MSJ_BENCH_MODEL,
#   REASONING_EFFORT and MSJ_BENCH_JSON_MODE=prompt, and the provider's key in the environment); base-url is then ignored.
#   MSJ_BENCH_PYTHON and MSJ_BENCH_OUT override the interpreter and the results root.
set -euo pipefail
if [[ $# -ne 3 ]]; then
  echo "Usage: OPENAI_API_KEY=... $0 <series> <expected-model-substring> <base-url-including-/v1>" >&2
  exit 2
fi
series="$1"; expect="$2"; base_url="$3"
hard="${MSJ_BENCH_HARD:-0}"
case "$hard" in
  0|1|only) ;;
  *) echo "Error: MSJ_BENCH_HARD is '$hard'; set it to 1 (standard and hard sets), only (hard sets), or 0 (standard sets)." >&2
     exit 2 ;;
esac
suite="${MSJ_BENCH_SUITE:-0}"
case "$suite" in
  0|1|only) ;;
  *) echo "Error: MSJ_BENCH_SUITE is '$suite'; set it to 1 (also run the suite), only (suite only), or 0 (skip the suite)." >&2
     exit 2 ;;
esac
ask="${MSJ_BENCH_ASK:-0}"
case "$ask" in
  0|1|only) ;;
  *) echo "Error: MSJ_BENCH_ASK is '$ask'; set it to 1 (also run the Ask suite), only (Ask suite only), or 0 (skip it)." >&2
     exit 2 ;;
esac
if [[ "$ask" == "only" ]]; then hard=0; suite=0; fi
backend="${MSJ_BENCH_BACKEND:-openai}"
server=(--backend "$backend")
if [[ "$backend" == "openai" ]]; then server+=(--base-url "$base_url"); fi
if [[ "$backend" == "openai" && -z "${OPENAI_API_KEY:-}" ]]; then
  echo "Error: OPENAI_API_KEY is not set; export the key llama-server was started with (--api-key)." >&2
  exit 2
fi
py="${MSJ_BENCH_PYTHON:-/workspace/build/my-smart-journal-phase0/.venv/bin/python}"
out="${MSJ_BENCH_OUT:-/workspace/build/my-smart-journal-phase0/results}"
bench="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$bench${PYTHONPATH:+:$PYTHONPATH}"
extra=()
if [[ -n "${MSJ_BENCH_REPETITION:-}" ]]; then extra+=(--repetition "$MSJ_BENCH_REPETITION"); fi
if [[ "${MSJ_BENCH_STREAM:-0}" == "1" ]]; then extra+=(--stream); fi
if [[ -n "${REASONING_EFFORT:-}" ]]; then extra+=(--reasoning-effort "$REASONING_EFFORT"); fi
if [[ "${MSJ_BENCH_TEMPLATE_KWARGS:-1}" == "0" ]]; then extra+=(--no-template-kwargs); fi
if [[ -n "${MSJ_BENCH_MAX_TOKENS:-}" ]]; then extra+=(--max-tokens "$MSJ_BENCH_MAX_TOKENS"); fi
if [[ -n "${MSJ_BENCH_SAMPLING:-}" ]]; then
  read -r -a sampling_args <<< "$MSJ_BENCH_SAMPLING"
  extra+=("${sampling_args[@]}")
fi

if [[ -n "${MSJ_BENCH_MODEL:-}" ]]; then extra+=(--model "$MSJ_BENCH_MODEL"); fi
json=()
if [[ -n "${MSJ_BENCH_JSON_MODE:-}" ]]; then json+=(--json-mode "$MSJ_BENCH_JSON_MODE"); fi

run() {
  "$py" -m msj_bench llm "${server[@]}" --expect-model "$expect" \
    --out-dir "$out" "${extra[@]}" "${json[@]}" "$@"
}
run_ask() {
  local cap=()
  if [[ -n "${MSJ_BENCH_ASK_MAX_TOKENS:-}" ]]; then cap+=(--max-tokens "$MSJ_BENCH_ASK_MAX_TOKENS"); fi
  "$py" -m msj_bench ask "${server[@]}" --expect-model "$expect" \
    --out-dir "$out" "${extra[@]}" "${cap[@]}" "$@"
}

# The smoke run covers free text and schema-constrained output; any failure (wrong model, auth,
# reasoning output, unsupported schema) stops here, before the full sets.
if [[ "$ask" != "only" ]]; then
  run --set synthetic --limit 1 --tasks cleanup,extract --label "smoke-$series" --series "smoke-$series"
fi
# The Ask smoke case needs a search, so it fails when the server does not turn the model's output into tool calls.
if [[ "$ask" != "0" ]]; then
  if ! run_ask --categories recall --limit 1 --label "smoke-$series-ask" --series "smoke-$series"; then
    if [[ "${MSJ_BENCH_ASK_SMOKE_OPTIONAL:-0}" != "1" ]]; then exit 1; fi
    echo "The Ask smoke case failed; continuing because MSJ_BENCH_ASK_SMOKE_OPTIONAL=1"
  fi
fi
echo "smoke ok: $series"
"$py" "$bench/scripts/check_smoke_usage.py" "$out" "$series"
# An acceptance sample catches failures before requesting the full benchmark sets.
if [[ "$ask" != "only" ]]; then
  run --set synthetic --limit 3 --tasks cleanup,extract --label "acceptance-$series" --series "acceptance-$series"
fi
if [[ "$ask" != "0" && "${MSJ_BENCH_ASK_SMOKE_OPTIONAL:-0}" != "1" ]]; then
  run_ask --categories recall --limit 3 --label "acceptance-$series-ask" --series "acceptance-$series"
fi
if [[ -n "${MSJ_BENCH_CONCURRENCY:-}" ]]; then extra+=(--concurrency "$MSJ_BENCH_CONCURRENCY"); fi

failed=()
if [[ "$hard" != "only" && "$suite" != "only" && "$ask" != "only" ]]; then
  run --set synthetic --tasks cleanup,summarize,extract,review --label "$series" --series "$series" || failed+=("synthetic")
  run --set synthetic-long --tasks summarize,extract --label "$series-long" --series "$series" || failed+=("synthetic-long")
  run --set compile --tasks compile --label "$series-compile" --series "$series" || failed+=("compile")
  run --set review-traps --tasks review --label "$series-review-traps" --series "$series" || failed+=("review-traps")
fi
if [[ "$hard" != "0" && "$suite" != "only" ]]; then
  # A later --max-tokens replaces the one in "extra".
  hard_extra=()
  if [[ -n "${MSJ_BENCH_HARD_MAX_TOKENS:-}" ]]; then hard_extra+=(--max-tokens "$MSJ_BENCH_HARD_MAX_TOKENS"); fi
  run --set synthetic-hard --tasks cleanup,summarize,extract,review --label "$series-hard" --series "$series" "${hard_extra[@]}" || failed+=("synthetic-hard")
  run --set synthetic-long-hard --tasks summarize,extract --label "$series-long-hard" --series "$series" "${hard_extra[@]}" || failed+=("synthetic-long-hard")
  run --set compile-hard --tasks compile --label "$series-compile-hard" --series "$series" "${hard_extra[@]}" || failed+=("compile-hard")
  run --set review-traps-hard --tasks review --label "$series-review-traps-hard" --series "$series" "${hard_extra[@]}" || failed+=("review-traps-hard")
fi
if [[ "$suite" != "0" ]]; then
  suite_extra=()
  if [[ -n "${MSJ_BENCH_SUITE_MAX_TOKENS:-}" ]]; then suite_extra+=(--max-tokens "$MSJ_BENCH_SUITE_MAX_TOKENS"); fi
  if [[ -n "${MSJ_BENCH_SUITE_RESUME:-}" ]]; then suite_extra+=(--resume "$MSJ_BENCH_SUITE_RESUME"); fi
  run --set summarize-suite --tasks summarize,extract --label "$series-suite" --series "$series" "${suite_extra[@]}" || failed+=("summarize-suite")
fi
if [[ "$ask" != "0" ]]; then
  ask_extra=()
  if [[ -n "${MSJ_BENCH_ASK_RESUME:-}" ]]; then ask_extra+=(--resume "$MSJ_BENCH_ASK_RESUME"); fi
  run_ask --label "$series-ask" --series "$series" "${ask_extra[@]}" || failed+=("ask-suite")
fi
if [[ ${#failed[@]} -gt 0 ]]; then
  echo "Error: runs with failed items or requests: ${failed[*]}. See the messages above and each run's results.jsonl under $out." >&2
  exit 1
fi
echo "round complete: $series (results under $out)"
