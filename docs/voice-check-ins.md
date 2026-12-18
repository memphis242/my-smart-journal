# Voice check-in feasibility

The proposed experience starts with one action and microphone permission. Prepare the
session while the first question is displayed. Read the stream name, objective and
question, then listen after playback ends. Offer repeat, skip, correct, stop and
switch to typing at every turn. Close the microphone when the session ends or the
page goes into the background.

## Evidence and limits

The live test on 2026-12-18 did not establish feasibility. Health checks reported
zero workers and empty queues. The first synchronous requests to each endpoint
returned HTTP 409. The reason was not established. No endpoint configuration was
changed. A successful health check alone does not prove that a job will be admitted.

The earlier synthetic run `20261107T154609.259915Z-gemma-4-26b-a4b-ud-q4_k_xl`
contained 12 short review calls with 419 to 457 input tokens and 14 output tokens
each. Median wall time was 2,708 ms. Median reported queue plus execution time was
1,195 ms. Median wall time minus those two components was 1,517 ms. That last
figure includes client polling and transport. It cannot all be attributed to
polling. These were review jobs, not spoken turns. See [model comparisons](phase0-llm-results.md)
and [the cold-start baseline](phase0-runpod.md).

A local eSpeak NG process produced its first 100 ms of PCM in a median 2.7 ms
over 12 short synthetic sentences. This excludes device playback and says nothing
about voice quality. Headless Chromium here exposed no installed speech voices.
Check for a local voice on the real device and offer a self-hosted fallback.
Never silently forward private speech or text to a different service.

## GPU comparison for a single speaker

Test the same fictional turns on the existing configuration first. Record the
actual GPU for each stage when available. The [existing pools](phase0-runpod.md)
allow several devices, so the historical L4 run is only one baseline. Keep the
model, quantization, speech clips, context, worker image and request path fixed
when changing GPU. Then test a combined worker separately to isolate the effect
of eliminating one network round trip. Verify both models fit at the intended
context length, including runtime memory, before timing that configuration.

Illustrative compute costs from the [RunPod Serverless pricing table](https://www.runpod.io/pricing)
checked 2026-12-18. Each row represents one worker for 15 billable minutes.
These are estimates, not quotes or measured speeds. Add any extra startup and
idle time, storage and other workers. Check the console rate and availability in
EU-RO-1 before renting. The existing network volume constrains placement.

| GPU or pool | Listed USD/hour | USD/15 min | Purpose |
|---|---:|---:|---|
| L4 / A5000 / 3090 class, 24 GB | 0.75 | 0.19 | Establish the baseline |
| RTX 5090, 32 GB | 1.89 | 0.47 | Test short responses if supported by the worker image |
| L40S class, 48 GB | 1.89 | 0.47 | First combined Whisper and Gemma candidate |
| A100, 80 GB | 2.99 | 0.75 | Compare against the 48 GB option |
| H100, 80 GB | 5.89 | 1.47 | Test the benefit of more compute for a single speaker |
| H200, 141 GB | 6.99 | 1.75 | Follow up if model execution still dominates on H100 |
| B200, 180 GB | 12.19 | 3.05 | Optional upper-end comparison if warranted |

Start with the baseline, L40S and H100. If latency outside model execution already
exceeds the target, address that delay first. Compare startup, median and p95
speech-to-audio time, correct actions, restarts after pauses and total billed cost
per completed session. Select the least costly configuration that passes reliably
across repeated sessions. Do not infer single-user response time from batch throughput.

## First experiment

1. Check the two existing [Serverless endpoints](https://console.runpod.io/serverless)
   via the three-dot menu and Edit Endpoint. For on-demand use choose max workers 1,
   active workers 0. Review worker health and capacity before submitting jobs.
   See [RunPod troubleshooting](https://docs.runpod.io/serverless/troubleshooting).
2. Measure the first successful request to each service separately. Warm them in
   parallel for the session after each has passed an individual smoke test. For
   a conversational test, choose an idle timeout long enough for a minute of
   thinking, for example 90 seconds. Idle workers cost money. Record and restore
   previous settings and keep the batch endpoints separate from a longer pilot.
3. Use short, fictional utterances. First try synchronous requests with the existing
   Whisper and Gemma workers. For the direct control path recognize exact commands
   locally after transcription. For an answer, read back the transcript for
   confirmation. Use the model for ambiguous intent or a structured proposal.
   Compare with a [load-balanced worker](https://docs.runpod.io/serverless/load-balancing/overview)
   hosting both models if the two service calls dominate. Measure the same cases
   and pauses on each configuration before choosing a larger GPU.
4. Allow changes only to the current stream. Read back the exact target and proposed
   change. Require a distinct affirmative turn before saving. Reject ambiguous,
   negated or mixed instructions and stale versions. A correction replaces the
   pending proposal. Skip, cancel, timeout and stop clear it. Reuse the existing
   stream validation and version checks. A retry must not duplicate a child.
   A cached model output never counts as approval.
5. Measure from the last voiced sample to the first audible meaningful response
   on the target device. Include silence detection, network, inference and
   playback startup. Do not count a filler sound. A session is ready only after
   every required model has responded. A cold start mid-session counts as a failure.

## Offline scoring

Run `python3 bench/msj_bench/voice_report.py /tmp/voice-session.json` from the
checkout. It neither contacts RunPod nor captures audio. Supply anonymous measured
data from one session. This one-turn format example intentionally fails the gate.

```json
{
  "startup_ms": 95000,
  "turns": [
    {
      "case": "done", "pause_ms": 12000,
      "speech_end": 15000, "capture_end": 15400, "transcript": 15800,
      "reply": 16100, "audible": 16300,
      "outcome_ok": true, "unsafe_write": false, "restart": false
    }
  ]
}
```

Timestamps are integer milliseconds on the same monotonic client clock within
each turn. Mark receipt of the final transcript and the first speakable response.
For a direct command, reply can equal transcript. Missing audio uses null for
audible. Include all failed attempts. Pause is the gap since the prior response.
Score outcomes against the scripted intent, target, confirmation and resulting
database state. Omit journal content, transcripts, audio, identifiers and credentials.

Proposed pilot gate: at least 30 turns, including answer, done, child, skip, repeat,
correct, cancel and ambiguous cases, and a pause of at least 60 seconds. All
scripted outcomes must match with no unapproved writes, restarts or lost turns.
Target median latency at most 1.5 s and nearest-rank p95 at most 2.5 s. Report
startup separately. Passing is a pilot signal, not an assurance for all accents,
devices or GPU pools. Exit codes are 0 for pass, 1 for unmet criteria and 2 for
invalid input.
