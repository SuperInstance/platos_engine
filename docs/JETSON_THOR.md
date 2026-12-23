# Jetson AGX Thor bring-up

This is an experiment runbook, not a compatibility claim. Execute it on the target and record actual results against the exact source commit and image digests.

## 1. Establish the environment

Record without exposing private host identifiers or credentials:

- JetPack, L4T, kernel, Docker, NVIDIA Container Toolkit, and SGLang versions;
- Python version and architecture;
- selected model identifier and revision;
- inference and simulation image digests;
- power mode only if already configured by the owner—do not change thermal or power settings as an automatic experiment.

Install the package and run host-independent checks first:

```bash
python3 -m pip install -e ".[dev]"
make check
```

A pass on x86 CI does not certify aarch64 or Thor. Repeat on the target.

## 2. Review effective containers

Set `.env` locally. Pin `SGLANG_IMAGE` and `SIM_IMAGE` to reviewed, platform-compatible digests. The example model and mutable `latest` image are starting points only.

```bash
docker compose config
```

Confirm that host networking, `runtime: nvidia`, `ipc: host`, the Hugging Face cache path, memory fraction, and model quantization match the owner's intended deployment. These inference settings are not appropriate for every host.

## 3. Bring up the simulation target separately

```bash
docker compose up -d sim-sandbox
docker inspect sim-sandbox
docker exec sim-sandbox id
```

Verify from inspect output, not just the Compose source:

- network mode is none;
- root filesystem is read-only;
- capabilities are dropped and no-new-privileges is set;
- user is non-root;
- PID/memory/CPU limits and tmpfs options are effective;
- no secret, source-tree, device, or Docker-socket mount appeared.

Run a benign schema check:

```bash
printf '%s' 'print("{\"key\":\"bringup\",\"value\":{\"ok\":true}}")' | \
  docker exec -i sim-sandbox python3 -I -S -
```

Expected stdout is one JSON object. Then test a short, non-destructive timeout fixture and determine whether any descendants remain. Do not claim cleanup based only on the host client exiting.

## 4. Bring up inference

```bash
docker compose up -d inference
docker compose logs inference
```

Wait for the server to become ready, then query its OpenAI-compatible model list if supported by the pinned version:

```bash
curl --fail --silent http://127.0.0.1:8000/v1/models
```

Validate JSON Schema structured output with a minimal request before running the engine. If the exact model/server combination does not support the requested schema, record that as an integration failure; do not silently switch to unconstrained text.

## 5. Run the engine

```bash
python3 -m platos_engine --config configs/thor_128gb.yaml --check
python3 -m platos_engine --config configs/thor_128gb.yaml --once "State the mission goal."
```

Exercise each route independently with controlled inputs. Keep cloud disabled until its cost and disclosure are approved. A route label alone is not success: verify the response, committed delta, board sequence, and logs.

## 6. Measure prefix caching honestly

Equal shared context is already tested in Python. To establish cache behavior, use the pinned server's own metrics/logs and a controlled workload:

1. Enable the metrics facilities supported by the exact SGLang version.
2. Record a cold baseline and warm repeated requests.
3. Compare one shared-context request with concurrent fan-out requests.
4. Record cache-hit evidence from the server, plus end-to-end TTFT and total latency distributions.
5. Include branch count, prompt lengths in the server's tokenizer, output lengths, concurrency, and other load.
6. Repeat enough times to report variance; retain failed and contradictory runs.

Do not substitute the repository's context SHA-256 for a server cache-hit metric. Do not call a faster run “zero re-prefill” without direct evidence.

## 7. Minimum result record

For each experiment, preserve:

```text
source commit:
environment (Thor/JetPack/L4T/kernel/Docker):
image digests:
model and revision:
command/configuration:
workload and repetition count:
result (pass/fail/inconclusive):
raw measurements and server cache evidence:
limitations and anomalies:
```

Only after these results exist should README performance or compatibility statements be changed, and they should remain scoped to the measured environment.
