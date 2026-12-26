# First-time DeepInfra setup

Use the **public model APIs** for this journal. Both configured models are
available through one account and one API key. You can skip the deployment
wizard, GPU selection and private endpoints.

| What you run | Model and current price page | Billing unit |
|---|---|---|
| Cleanup, review, revisions, summaries, extraction and compilation | [meta-models/Muse-Glimmer-1.5-30B](https://deepinfra.com/meta-models/Muse-Glimmer-1.5-30B/api) | Input and output tokens |
| Speech recognition | [openai/whisper-large-v3-turbo](https://deepinfra.com/openai/whisper-large-v3-turbo/api) | Minutes of audio |

**Check the queue before selecting Run batch.** This sends all eligible work
to DeepInfra, including other queued entries and any compilation inputs.
One recording can incur multiple charges because transcription, each writing
task, reviews and corrections are separate requests. The nightly run stays on
the PC and embeddings stay on the VPS. If you want to keep an entry at home,
wait for nightly processing or use `msj-cli run-batch --home` while the PC
services are running.

## 1. Create the account and set a budget

1. Open [DeepInfra sign-in](https://deepinfra.com/login). Choose Google,
   GitHub or email signup and complete any verification. Save your sign-in
   method in your password manager. See [account setup](https://docs.deepinfra.com/account/signing-in).
2. Open [Billing](https://deepinfra.com/dash/billing). Choose prepayment or
   add a payment card. For a first test, I recommend a small prepaid balance,
   automatic top-ups off if offered, and a spending limit you are comfortable
   with. Check the displayed limit period and save. Review [pricing](https://deepinfra.com/pricing)
   before making requests. The smoke tests below are billable.
3. Read the [inference privacy policy](https://docs.deepinfra.com/account/data-privacy)
   and check the retention label on **both** model pages above. Both currently
   display **Zero retention**. DeepInfra says it processes ordinary inference
   content in memory and keeps operational metadata such as cost and request
   ID. The provider still receives the contents during processing.
   The journal's manual batch issues individual API requests. DeepInfra's
   separate bulk API can retain data on disk. Avoid uploading journal files
   to that API or pasting them into playgrounds. Review the policy again
   before changing models, especially for third-party providers.

## 2. Create a dedicated key

1. Open [API keys](https://deepinfra.com/dash/keys) and create a key for
   this installation, for example `msj-production`.
2. Select only **`inference`**. Clear the other default scopes. This covers
   chat and transcription. The worker uses fixed model IDs and needs no
   permission to manage models, deployments, billing, keys or bulk jobs.
   Check the saved [key scopes](https://docs.deepinfra.com/account/authentication).
3. Copy the secret when shown and save it in your password manager.
   Keep it out of the repository, client apps, PC inference services and
   shell history. Use a different secret for the NetBird gateway.

You can pause here until the VPS is ready. The worker needs outbound HTTPS
to `api.deepinfra.com`. DeepInfra needs no inbound access to your mesh.

## 3. Test both APIs from the VPS

Use a Bash shell on the VPS, ideally before installing the worker. Have a
short **fictional** spoken WAV file called `synthetic.wav` in the current
directory. For example, record yourself saying “The blue robot planted three
trees.” Check the file before uploading it. Both tests use the production
API paths and send the key through standard input to curl.

```bash
(
  set -eu
  set +x
  test -s synthetic.wav || { echo 'Place a synthetic.wav recording here first.' >&2; exit 1; }
  read -rsp 'DeepInfra API key ' key
  echo
  : "${key:?Missing API key}"
  deepinfra_test() {
    printf 'Authorization: Bearer %s\n' "$key" |
      curl -q --silent --show-error --fail-with-body --max-time 180 -H @- "$@"
    echo
  }
  deepinfra_test https://api.deepinfra.com/v1/openai/chat/completions \
    --json '{"model":"meta-models/Muse-Glimmer-1.5-30B","messages":[{"role":"user","content":"Say hello in five words."}],"reasoning_effort":"low","max_tokens":512,"stream":false}'
  deepinfra_test https://api.deepinfra.com/v1/inference/openai/whisper-large-v3-turbo \
    -F audio=@synthetic.wav
)
```

The first JSON response should contain an answer under
`choices[0].message.content`. The second should contain your spoken sentence
under `text`. Check usage in the dashboard once it updates. The subshell
discards the key variable on exit. Never use verbose curl tracing with a
real key. See the [chat API](https://docs.deepinfra.com/chat/overview) and
[Whisper examples](https://docs.deepinfra.com/tutorials/whisper).

## 4. Connect the worker

At [VPS runbook step 11](RUNBOOK.md#step-11-write-the-secrets-box), enter
the same key at the DeepInfra prompt. The resulting file is
`/srv/msj/secrets/app.env` on the encrypted volume, owned by root with mode
0600. It holds two separate entries, `HOME_INFERENCE_API_KEY` and
`DEEPINFRA_API_KEY`. Leave the six `[on_demand_tasks.*]` sections of
[the production template](../../deploy/config.production.toml) unchanged.
The backend adds the chat and speech paths to the configured base URL.

After runbook step 12, [test the app with fictional recordings](../../deploy/home/README.md#5-test-both-routes-before-recording-private-entries).
Confirm the manual batch completes with the PC services off. Inspect the
queue for errors and compare dashboard usage with the two direct tests.
A direct chat response alone does not exercise structured output or review.

## If something fails

| Symptom | Check |
|---|---|
| 401 or 403 | Check the key is active and has `inference`. Paste the secret, without a `Bearer` prefix. |
| Payment or quota error | Check available balance, payment method and spending limits before retrying. |
| 404 | Check the exact model ID, capitalisation and endpoint against the two model pages. |
| Speech request fails | Try a short WAV first. Check the native multipart field is `audio`, then test your actual client recording format with fictional speech. |
| 429 or 5xx | Check [rate limits](https://docs.deepinfra.com/account/rate-limits) and service availability. Let the queue's retry delay expire. |
| Direct tests pass but the worker fails | Check the queue's job error and `journalctl -u msj-worker -n 50`. Confirm the variable name and restart the worker after secret changes. Avoid printing the environment. |

For routine rotation, create and test a replacement key, change only
`DEEPINFRA_API_KEY` in the encrypted file, run `systemctl restart msj-worker`
on the VPS and verify a fictional batch before revoking the old key.
If a key leaks, revoke it immediately and inspect usage.

## Only if a future model is missing from the catalog

DeepInfra documents a [managed Custom LLM service](https://docs.deepinfra.com/private-models/custom-llms).
**Running instances incur GPU-hour charges even when idle.** Review
[private pricing and scaling](https://docs.deepinfra.com/private-models/overview)
and the account spending limit before creating one.

1. In [Deployments](https://deepinfra.com/dash/deployments), choose
   **New deployment** and **Custom LLM**. Supply the supported model repository
   and a deployment name. Use the dashboard for administration and leave the
   worker key scoped to inference.
2. Choose enough GPU memory for weights and context. For intermittent use,
   start with minimum instances 0 and maximum 1 where supported. Check the
   price and expect a startup delay after scaling to zero.
3. Once ready, copy the deployment ID. Repeat the chat test with
   `"model":"deploy_id:YOUR_ID"` and omit Muse-specific reasoning options.
   Confirm the model supports the structured JSON outputs used by the journal.
4. In `/etc/msj/config.toml`, change `model` only in the relevant
   `[on_demand_tasks.*]` sections. To replace Muse everywhere on demand,
   update cleanup, review, summarize, extract and compile. Restart the worker
   and test with fictional entries. Verify idle instances scale down and stop
   or delete unused deployments in the dashboard.

**For custom speech**, the documented Custom LLM wizard covers language
models. I could not verify a self-service speech deployment wizard. Before
paying, confirm with DeepInfra that the chosen ASR model can expose
`POST /v1/inference/<model>` with multipart `audio` and a JSON `text` result.
If supported, test the assigned path, then change only
`[on_demand_tasks.transcribe].model` to that model identifier. Other contracts
need an adapter. The stock Whisper route requires no private deployment.
