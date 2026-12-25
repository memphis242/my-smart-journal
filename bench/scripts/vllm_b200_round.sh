#!/usr/bin/env bash
# One benchmark round on a B200 Pod with vLLM: create the Pod, run model_round_openai.sh, always delete the Pod.
#
# Usage: bench/scripts/vllm_b200_round.sh muse|qwen4
# Environment: every MSJ_BENCH_* variable of model_round_openai.sh (MSJ_BENCH_SUITE, MSJ_BENCH_HARD, MSJ_BENCH_ASK, MSJ_BENCH_OUT, ...);
#   MSJ_BENCH_SERIES and MSJ_BENCH_CONCURRENCY (default 128); MSJ_POD_MAX_MINUTES (default 75), after which the Pod is deleted whatever happens;
#   MSJ_POD_KEEP_MINUTES=N (default 0) keeps the Pod N minutes after a successful round so that others can use it, and writes its URL,
#   model and key to a file only you can read (MSJ_POD_KEEP_DIR, default the results root's "pods"); both are deleted when the time is up.
#   Deletion is done from this machine, so it is late if the machine sleeps or is off.
#   MSJ_POD_GPU (default "NVIDIA B200"). This starts a paid Pod. The server key is random and lives only in this process.
set -euo pipefail
umask 077
if [[ $# -ne 1 ]]; then echo "Usage: $0 muse|qwen4" >&2; exit 2; fi
# The context limit covers prompt and output together, so Ask answers get a smaller output cap (65,536) than single requests.
common=(--port 8000 --max-model-len 147456 --max-num-seqs 256 --max-num-batched-tokens 32768)
case "$1" in
  muse)
    image=vllm/vllm-openai:muse-glimmer-15; cuda=13.0; model=meta-models/Muse-Glimmer-1.5-30B-NVFP4
    series=muse-glimmer-1.5-30b-nvfp4-vllm; sampling="--temperature 1.0 --top-p 0.95 --top-k 64"
    server=(--reasoning-parser muse_glimmer --enable-auto-tool-choice --tool-call-parser muse_glimmer
            --speculative-config.method dflash --speculative-config.model "$model-assistant"
            --speculative-config.num_speculative_tokens 15
            --speculative-config.num_speculative_tokens_per_batch_size "[[1,7,15],[8,31,7],[32,256,3]]") ;;
  qwen4)
    image=vllm/vllm-openai:qwen4; cuda=13.2; model=Qwen/Qwen4-35B-A3B-FP8
    # Sampling from the model card (thinking mode) and generation_config.json. At temperature 0 some answers never stop reasoning.
    series=qwen4-35b-a3b-fp8-vllm-sampled; sampling="--temperature 1.0 --top-p 0.95 --top-k 20"
    server=(--trust-remote-code --disable-flashinfer-autotune --kv-cache-dtype nvfp4 --attention-config.indexer_kv_dtype fp8
            --reasoning-parser qwen4 --enable-auto-tool-choice --tool-call-parser qwen4
            --language-model-only --speculative-config.method mtp
            --speculative-config.num_speculative_tokens 3 --speculative-config.index_share_for_mtp_iteration true) ;;
  *) echo "Error: unknown model '$1'; use muse or qwen4" >&2; exit 2 ;;
esac
minutes="${MSJ_POD_MAX_MINUTES:-75}"
[[ "$minutes" =~ ^[1-9][0-9]*$ ]] || { echo "Error: MSJ_POD_MAX_MINUTES must be a positive whole number, got '$minutes'" >&2; exit 2; }
keep="${MSJ_POD_KEEP_MINUTES:-0}"
[[ "$keep" =~ ^[0-9]+$ ]] || { echo "Error: MSJ_POD_KEEP_MINUTES must be a whole number, got '$keep'" >&2; exit 2; }
keep_dir="${MSJ_POD_KEEP_DIR:-${MSJ_BENCH_OUT:-/workspace/build/my-smart-journal-phase0/results}/../pods}"
for tool in runpodctl jq openssl curl; do
  command -v "$tool" >/dev/null || { echo "Error: $tool is not on PATH" >&2; exit 2; }
done
here="$(cd "$(dirname "$0")" && pwd)"
if [[ "${MSJ_BENCH_ASK:-0}" != 0 ]]; then
  # Checked before the Pod exists: a missing embedding model must not cost GPU time.
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$here/.." "${MSJ_BENCH_PYTHON:-/workspace/build/my-smart-journal-phase0/.venv/bin/python}" - <<'PY'
import sys
from msj_bench.ask_embed import default_encoder
from msj_bench.runpod_client import BenchmarkError
try:
    default_encoder()
except BenchmarkError as exc:
    sys.exit(f"Error: {exc}")
PY
fi
work="$(mktemp -d)"
key="$(openssl rand -hex 24)"
started=$SECONDS
if ! runpodctl pod create --name "msj-bench-vllm-$1" --gpu-id "${MSJ_POD_GPU:-NVIDIA B200}" --image "$image" \
    --container-disk-in-gb 120 --ports 8000/http --ssh=false --min-cuda-version "$cuda" \
    --env "$(jq -nc --arg key "$key" '{VLLM_API_KEY: $key, VLLM_ENGINE_READY_TIMEOUT_S: "3600"}')" \
    --docker-args "--model $model --served-model-name $model ${common[*]} ${server[*]}" > "$work/pod.json" 2> "$work/pod.err"; then
  echo "Error: the Pod was not created: $(sed "s/$key/<key>/g" "$work/pod.err")" >&2
  echo "Check 'runpodctl pod list' in case it exists anyway." >&2
  exit 1
fi
pod="$(jq -r .id "$work/pod.json")"
[[ -n "$pod" && "$pod" != null ]] || { echo "Error: no Pod id returned; check 'runpodctl pod list' and delete it by hand" >&2; exit 1; }
echo "pod $pod created; deleted after $minutes minutes at the latest"

# Deletes the Pod (and the connection file, if given) after some minutes of wall-clock time, retrying until it is gone. It runs in
# its own process group, so it survives this script and can be ended as a whole.
delete_later() {
  # shellcheck disable=SC2016  # expanded by the inner shell
  setsid bash -c 'end=$(( $(date +%s) + $1 * 60 )); while (( $(date +%s) < end )); do sleep 15; done
    until runpodctl pod delete "$2" || ! runpodctl pod list | grep -q "$2"; do sleep 30; done; [[ -z "$3" ]] || rm -f "$3"' \
    _ "$1" "$pod" "${2:-}" >/dev/null 2>&1 < /dev/null &
  timer=$!
}

finish() {
  local status=$?
  if (( status == 0 && keep > 0 )); then
    local old=$timer file="$keep_dir/$pod.env"
    if mkdir -p "$keep_dir" && printf 'MSJ_POD_URL=%s\nMSJ_BENCH_MODEL=%s\nOPENAI_API_KEY=%s\n' "$url/v1" "$model" "$key" > "$file"; then
      delete_later "$keep" "$file"
      kill -- "-$old" 2>/dev/null || true
      echo "pod $pod stays up until $(date -d "+$keep minutes" +%H:%M); connection details: $file"
      exit 0
    fi
    echo "Error: could not write $file, so the pod is deleted now" >&2
  fi
  timeout 30 runpodctl pod logs "$pod" --source container --tail 5000 2>/dev/null | sed "s/$key/<key>/g" > "$work/server.log" || true
  for _ in 1 2 3 4 5; do
    if runpodctl pod delete "$pod" >/dev/null; then
      kill -- "-$timer" 2>/dev/null || true
      echo "pod deleted after $(( (SECONDS - started) / 60 )) minutes; server log: $work/server.log"
      exit "$status"
    fi
    sleep 5
  done
  echo "Error: could not delete Pod $pod; it is still billing. Run: runpodctl pod delete $pod" >&2
  exit 1
}
delete_later "$minutes"
trap finish EXIT
trap 'exit 143' TERM INT HUP

url="https://$pod-8000.proxy.runpod.net"
until [[ "$(curl -s -m 8 -o /dev/null -w '%{http_code}' "$url/health" || true)" == 200 ]]; do
  if (( SECONDS - started > minutes * 60 * 2 / 3 )); then echo "Error: the server was not ready in $(( minutes * 2 / 3 )) minutes" >&2; exit 1; fi
  problem="$(timeout 15 runpodctl pod logs "$pod" --source container 2>/dev/null | grep -m1 -E 'unrecognized arguments|error: argument|ValidationError|Engine core initialization failed|OutOfMemoryError' | sed "s/$key/<key>/g" | cut -c1-400 || true)"
  if [[ -n "$problem" ]]; then echo "Error: the server failed to start: $problem" >&2; exit 1; fi
  sleep 10
done
echo "server ready after $(( (SECONDS - started) / 60 )) minutes"

round=$SECONDS
status=0
OPENAI_API_KEY="$key" MSJ_BENCH_MODEL="$model" MSJ_BENCH_STREAM=1 MSJ_BENCH_JSON_MODE=prompt \
  MSJ_BENCH_CONCURRENCY="${MSJ_BENCH_CONCURRENCY:-128}" REASONING_EFFORT="${REASONING_EFFORT:-low}" \
  MSJ_BENCH_SAMPLING="${MSJ_BENCH_SAMPLING:-$sampling}" MSJ_BENCH_MAX_TOKENS="${MSJ_BENCH_MAX_TOKENS:-131072}" \
  MSJ_BENCH_ASK_MAX_TOKENS="${MSJ_BENCH_ASK_MAX_TOKENS:-65536}" \
  "$here/model_round_openai.sh" "${MSJ_BENCH_SERIES:-$series}" "${model##*/}" "$url/v1" || status=$?
echo "benchmark took $(( SECONDS - round )) s"
exit "$status"
