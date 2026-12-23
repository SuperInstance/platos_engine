# Security boundaries

Plato's Engine orchestrates model-generated proposals and optionally executes model-generated Python. Treat both as untrusted input.

## State integrity

The main integrity boundary is not prompt wording; it is deterministic code:

- Models cannot set worker source, agent identity, or expected sequence in `ModelDelta`.
- Only `Gatekeeper` mutates authoritative state.
- Reserved mission keys cannot be changed by normal deltas.
- Strict schemas reject unknown fields at external model boundaries.
- Nested-value, byte, depth, finiteness, and transcript checks run before commit.
- Stale async writes are rejected rather than silently applied.
- Live state is published only after the complete candidate commits successfully.

These controls reduce accidental drift and stale writes. They do not prove that a fact proposed by a model is true. `evidence_ref` is metadata, not cryptographic provenance.

## Simulation threat model

The Compose simulation service is configured with:

- `network_mode: none`;
- read-only root filesystem;
- numeric non-root user `65532:65532`;
- all Linux capabilities dropped;
- `no-new-privileges`;
- PID, memory, and CPU limits;
- a small `noexec`, `nosuid`, `nodev` temporary filesystem;
- no Docker socket or host source tree mount.

The worker adds no-shell argv execution, isolated Python flags, script/output caps, schema validation, and a host-side timeout. It never falls back to host Python.

**This is not a guarantee of safe arbitrary-code execution.** Containers share the host kernel. Kernel vulnerabilities, runtime misconfiguration, image compromise, resource exhaustion, and implementation bugs remain relevant. The host timeout kills the Docker client process; descendant cleanup inside the container is explicitly unverified. Use a stronger isolation boundary—such as a separately hardened VM or disposable host—for genuinely hostile workloads.

Before running simulations on a new host:

1. Review and pin the simulation image by digest.
2. Run `docker compose config` and inspect the effective values.
3. Start only `sim-sandbox` and verify its actual inspect configuration.
4. Confirm the process user, network namespace, mounts, capabilities, PID limit, and resource limits.
5. Test timeout and descendant behavior with owner-approved, non-destructive fixtures.
6. Keep Docker and the host kernel patched.

Do not mount credentials, sensitive directories, host devices, or the Docker socket into the simulation container.

## Cloud disclosure and cost

Cloud escalation sends the shared prompt context to the configured provider. That context includes the mission, bounded board projection, and current user turn. Do not place secrets or regulated data in those inputs unless the provider arrangement explicitly permits it.

Cloud escalation is disabled by default. Enabling it can incur cost. API keys come from the local environment or `.env`; `.env` is ignored by Git. Errors deliberately omit provider response bodies and transport details that could contain sensitive diagnostics.

## Inference transport

The client supports HTTP for loopback development and HTTPS for remote providers. Use HTTPS for non-loopback traffic. Validate endpoint ownership and TLS settings outside this package. A configured `api_key` becomes a bearer token and is never printed by the CLI.

Non-200 responses, malformed envelopes, truncation, and schema failures are explicit errors. The client does not retry automatically: retries can duplicate cost and need endpoint-specific policy.

## Operational checklist

- Pin reviewed model and simulation images for reproducible deployments.
- Keep cloud disabled until disclosure and cost are approved.
- Keep `.env`, `state/`, scratchpads, model weights, and private traces out of Git.
- Run CI without production credentials.
- Treat cache metrics and logs as potentially sensitive because prompts or tenant metadata may be nearby.
- Review changes to security configuration and tests with the same care as runtime code.
