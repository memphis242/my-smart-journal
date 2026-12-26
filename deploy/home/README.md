# Nightly inference on Fedora 44 Workstation

The VPS owns the queue and embeddings. Each day at **07:00 UTC** (01:00 CST or
02:00 CDT) its worker takes one snapshot of eligible work. Your PC loads the models
at **06:45 UTC** and stops the gateway and both servers at **11:00 UTC** (05:00
CST or 06:00 CDT), even if a request is in flight. This fixed cutoff keeps CPU
and RAM available during the day. Adjust both timer entries, the checks in
`apply-window` and `nightly_hour_utc` together. The PC must be powered on and
awake. The timer controls services only. Disable automatic suspend on AC in
GNOME Power settings for overnight runs. A reboot or wake outside the window
leaves the services off. A missed VPS run waits for the next night.

**Run batch** in a client, `POST /api/v1/batches/run` and plain `msj run-batch`
authorize sending the **whole eligible queue**, including existing audio,
journal text and compilation inputs, to DeepInfra. There is no automatic
cloud fallback. To process immediately on the PC use **`msj-cli run-batch --home`**
on the VPS with the home services running. A failed request stays visible in
the queue. Retries follow the next batch's route and respect backoff and attempt
limits. Check failed jobs after outages and retry them once service is restored.

## 1. Connect the two peers

You can build the servers and download weights in step 2 before provisioning
the VPS. Once both peers are enrolled through the [VPS runbook](../../docs/deploy/RUNBOOK.md),
return here to configure the mesh and gateway.
Run `netbird status` on each machine. Record their NetBird IPv4 addresses,
not public or Wi-Fi addresses. This config assumes the default 100.64.0.0/10
range. In NetBird create separate groups containing just the VPS and just
the workstation. Allow one-way TCP from the VPS group to the workstation
group on port 9080. Review existing broad policies including Default, preserving
your administrative access. No router port forwarding is needed.

The gateway binds only to the PC mesh IP and checks both the VPS source and
a bearer key. NetBird encrypts HTTP inside the tunnel. Both model servers
listen only on loopback, accessible to other local processes. Use a trusted
workstation with encrypted disks and swap. Keep SELinux enforcing. If firewalld
blocks the mesh, inspect `sudo firewall-cmd --get-active-zones` and allow only
the VPS IP on the NetBird interface's zone. Never open the public interface.

## 2. Build the CPU servers and fetch weights once

Run as your ordinary Fedora account. Allow roughly 35 GiB free for weights,
source and builds. Use a trusted release of each project that supports these
weights. The commands record the exact commits for repeat builds. Review the
[llama.cpp](https://github.com/ggml-org/llama.cpp) and
[whisper.cpp](https://github.com/ggml-org/whisper.cpp) sources before building.

```bash
sudo dnf install gcc-c++ git cmake ninja-build libcurl-devel openssl-devel ffmpeg-free caddy
mkdir -p ~/msj-build
cd ~/msj-build
git clone --depth 1 https://github.com/ggml-org/llama.cpp
git clone --depth 1 https://github.com/ggml-org/whisper.cpp
for project in llama.cpp whisper.cpp
do
    git -C "$project" rev-parse HEAD > "$project.commit"
    cmake -S "$project" -B "$project/build" -G Ninja -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF
done
cmake --build llama.cpp/build --target llama-server --parallel 8
cmake --build whisper.cpp/build --target whisper-server --parallel 8
curl -fL --retry 3 -O https://huggingface.co/unsloth/Muse-Glimmer-1.5-30B-GGUF/resolve/main/Muse-Glimmer-1.5-30B-UD-Q4_K_XL.gguf
bash whisper.cpp/models/download-ggml-model.sh large-v3-turbo
sha256sum *.gguf whisper.cpp/models/ggml-large-v3-turbo.bin
```

Compare hashes to the [Muse 4-bit file](https://huggingface.co/unsloth/Muse-Glimmer-1.5-30B-GGUF/blob/main/Muse-Glimmer-1.5-30B-UD-Q4_K_XL.gguf)
and [Whisper Turbo file](https://huggingface.co/ggerganov/whisper.cpp/blob/main/ggml-large-v3-turbo.bin)
before installing. The [journal comparison](../../docs/model-comparisons/index.html)
selected Muse Glimmer 1.5 30B over Qwen4-35B-A3B and Gemma 4 26B-A4B.
Start with 12 CPU threads, one slot and 32K context. Increase context for
large compilations if memory allows. Use the same model alias in the launcher
and TOML. The server's alias check cannot verify weight bytes.

```bash
sudo install -d /opt/msj-home
sudo install -m 755 llama.cpp/build/bin/llama-server whisper.cpp/build/bin/whisper-server /opt/msj-home/
sudo install -m 644 Muse-Glimmer-1.5-30B-UD-Q4_K_XL.gguf whisper.cpp/models/ggml-large-v3-turbo.bin /opt/msj-home/
sudo install -d -m 700 /etc/msj-home
openssl rand -hex 32
sudoedit /etc/msj-home/gateway.env
```

Save that random key in your password manager. Put three lines in the file,
substituting your actual addresses and key. Only the gateway and VPS need it.

```ini
HOME_MESH_IP=100.64.0.1
VPS_MESH_IP=100.64.0.2
HOME_INFERENCE_API_KEY=replace-with-the-64-hex-digits
```

## 3. Install and test on the PC

From **deploy/home** in this checkout, run the following. Leave the distribution's
standalone caddy.service disabled unless using it for something else.

```bash
sudo chmod 600 /etc/msj-home/gateway.env
sudo install -m 755 start-* apply-window /opt/msj-home/
sudo install -m 644 Caddyfile /opt/msj-home/
sudo install -m 644 *.service *.target *.timer /etc/systemd/system/
sudo install -D -m 644 msj-home@gateway.service.d/credentials.conf /etc/systemd/system/msj-home@gateway.service.d/credentials.conf
sudo restorecon -RF /opt/msj-home /etc/msj-home /etc/systemd/system
sudo systemctl daemon-reload
sudo systemctl start msj-home.target
systemctl status msj-home@{llm,stt,gateway}.service
curl -fsS http://127.0.0.1:9081/health
ss -ltn | grep -E ':908[012] '
```

Wait for model loading. Only 9080 should bind to the mesh. Try the following
on the VPS in Bash with a short synthetic recording. Without authorization the
gateway should return 403. With authorization expect chat choices and transcript
text. Test a recording in each client format you use. Fedora's ffmpeg-free
codec support varies, especially for AAC. Check `ffmpeg -decoders` on the PC
if conversion fails. Service output is suppressed to avoid persisting journal
content. For diagnosis stop the target and run the affected model's start script
in a terminal with synthetic data only. Inspect `journalctl -u 'msj-home*'`
for systemd startup errors and `sudo ausearch -m AVC -ts recent` for SELinux denials.

```bash
base=http://100.64.0.1:9080/v1  # substitute PC mesh IP
curl -i "$base/chat/completions"
read -rsp 'Home key ' key; echo
printf 'Authorization: Bearer %s\n' "$key" | curl -fsS -H @- "$base/chat/completions" \
  --json '{"model":"Muse-Glimmer-1.5-30B-UD-Q4_K_XL","messages":[{"role":"user","content":"Say hello"}]}'
printf 'Authorization: Bearer %s\n' "$key" | curl -fsS -H @- "$base/audio/transcriptions" \
  -F file=@synthetic.wav -F model=large-v3-turbo
unset key
```

Back on Fedora, stop the manual test and enable only the timer. Verify the
three services stop together. To disable automation, disable the timer with
`--now` and stop the target too.

```bash
sudo systemctl stop msj-home.target
systemctl is-active msj-home@{llm,stt,gateway}.service
sudo systemctl enable --now msj-home-window.timer
systemctl list-timers msj-home-window.timer
```

## 4. Configure the first VPS install

1. At step 11 of the [VPS runbook](../../docs/deploy/RUNBOOK.md), edit
   `/etc/msj/config.toml`. Bootstrap installs the production template for you.
   Replace every `100.64.0.1` with the workstation's NetBird IPv4 address.
2. Set `HOME_INFERENCE_API_KEY` and `DEEPINFRA_API_KEY` in
   `/srv/msj/secrets/app.env` (root:root 0600). Use the workstation's random
   home key and a separate DeepInfra key. Keep the DeepInfra key off the PC
   and RunPod credentials off both production services.
3. Complete step 12 of the runbook. The production worker requires both
   routing tables and a nightly hour. On startup it reports a heartbeat and
   waits for the next scheduled time or manual request.

## 5. Test both routes before recording private entries

Start with an empty journal. Use short fictional voice entries so each test
exercises transcription and the language model.

1. Run `sudo systemctl start msj-home.target` on Fedora and wait for the
   health check in step 3. Save a fictional recording in the app. Check that
   it queues, then run `msj-cli run-batch --home` as root on the VPS. Inspect
   the transcript, cleaned text, summary and job statuses in the app.
2. Stop the PC services with `sudo systemctl stop msj-home.target`. Confirm
   the timer remains enabled. Check that the first batch finished successfully
   and that the queue contains no personal data.
3. Save a second fictional recording and select **Run batch**. This makes
   billable DeepInfra requests. Check the outputs and verify that the next
   nightly batch is still scheduled for 07:00 UTC.
4. Leave one more fictional entry queued overnight. Check its results the
   next morning and confirm all three PC services are inactive after 11:00 UTC.

## Optional custom deployments

The defaults use DeepInfra's public [Muse API](https://deepinfra.com/meta-models/Muse-Glimmer-1.5-30B/api)
and [Whisper API](https://deepinfra.com/openai/whisper-large-v3-turbo/api).
For a model outside the catalog, create a managed private deployment in
DeepInfra, then edit only the relevant `[on_demand_tasks.*]` model values.
Use the [chat deployment selector](https://docs.deepinfra.com/chat/overview)
`deploy_id:YOUR_ID` for chat-compatible LLMs. For custom speech the deployment
must expose the [native multipart contract](https://docs.deepinfra.com/tutorials/whisper)
at `/v1/inference/<model>`, accepting `audio` and returning JSON with `text`.
Use its assigned model path. Verify the chosen deployment supports that contract
and your audio formats before switching. Arbitrary custom handlers require an
adapter. Restart the worker after edits. The app neither provisions GPUs nor
switches providers on error.
