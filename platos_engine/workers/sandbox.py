"""Bounded, non-shell execution inside a pre-hardened Docker container."""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from platos_engine.state import DeltaProposal, DeltaSource


class SandboxError(RuntimeError):
    """Simulation failed, timed out, or produced untrusted invalid output."""


class SimulationOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    value: Any
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    evidence_ref: str | None = Field(default=None, max_length=256)


@dataclass(frozen=True)
class SandboxResult:
    proposal: DeltaProposal
    duration_ms: int


async def _drain(stream: asyncio.StreamReader, cap: int) -> tuple[bytes, bool]:
    """Drain to prevent pipe deadlock while retaining at most ``cap`` bytes."""
    retained = bytearray()
    truncated = False
    while chunk := await stream.read(8192):
        remaining = cap - len(retained)
        if remaining > 0:
            retained.extend(chunk[:remaining])
        if len(chunk) > remaining:
            truncated = True
    return bytes(retained), truncated


class SandboxWorker:
    """Execute Python through ``docker exec`` with bounded I/O and no host fallback.

    Container networking, privileges, and cgroup limits must be enforced by the
    container configuration. This class does not claim Docker is a complete
    untrusted-code security boundary.
    """

    def __init__(
        self,
        *,
        container_name: str = "sim-sandbox",
        exec_timeout_sec: float = 20.0,
        max_stdout_bytes: int = 8192,
        max_script_bytes: int = 16000,
        allow_network: bool = False,
        docker_binary: str = "docker",
    ) -> None:
        if allow_network:
            raise ValueError("networked generated-code execution is not supported")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", container_name):
            raise ValueError("invalid simulation container name")
        if exec_timeout_sec <= 0 or max_stdout_bytes < 1 or max_script_bytes < 1:
            raise ValueError("sandbox timeout and byte limits must be positive")
        self.container_name = container_name
        self.exec_timeout_sec = exec_timeout_sec
        self.max_stdout_bytes = max_stdout_bytes
        self.max_script_bytes = max_script_bytes
        self.docker_binary = docker_binary

    async def run(self, script: str, board_seq: int) -> SandboxResult:
        encoded = script.encode("utf-8")
        if not encoded or len(encoded) > self.max_script_bytes or "\x00" in script:
            raise SandboxError("simulation script is empty, oversized, or contains NUL")
        argv = (
            self.docker_binary,
            "exec",
            "-i",
            self.container_name,
            "python3",
            "-I",
            "-S",
            "-",
        )
        started = time.monotonic()
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except (OSError, FileNotFoundError) as error:
            raise SandboxError("Docker simulation runtime is unavailable") from error
        assert process.stdin is not None
        assert process.stdout is not None
        assert process.stderr is not None
        stdin = process.stdin
        stdout_pipe = process.stdout
        stderr_pipe = process.stderr
        stdout_task = asyncio.create_task(_drain(stdout_pipe, self.max_stdout_bytes))
        stderr_task = asyncio.create_task(_drain(stderr_pipe, self.max_stdout_bytes))

        async def execute() -> tuple[int, bytes, bool, bytes, bool]:
            try:
                stdin.write(encoded)
                await stdin.drain()
                stdin.close()
            except BrokenPipeError:
                pass
            return_code = await process.wait()
            stdout, stdout_truncated = await stdout_task
            stderr, stderr_truncated = await stderr_task
            return return_code, stdout, stdout_truncated, stderr, stderr_truncated

        async def stop_host_client() -> None:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)

        try:
            return_code, stdout, stdout_truncated, _, stderr_truncated = await asyncio.wait_for(
                execute(), timeout=self.exec_timeout_sec
            )
        except TimeoutError:
            await stop_host_client()
            raise SandboxError(
                "simulation timed out; host client was killed, container descendant cleanup is unverified"
            ) from None
        except asyncio.CancelledError:
            await stop_host_client()
            raise
        except Exception as error:
            await stop_host_client()
            raise SandboxError(f"simulation execution failed: {type(error).__name__}") from error
        if stdout_truncated or stderr_truncated:
            raise SandboxError("simulation output exceeded the configured byte limit")
        if return_code != 0:
            raise SandboxError(f"simulation exited with status {return_code}")
        try:
            output = SimulationOutput.model_validate(json.loads(stdout))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise SandboxError("simulation stdout was not one schema-valid JSON object") from error
        proposal = DeltaProposal(
            source=DeltaSource.SIMULATION,
            agent_id="sandbox-1",
            op="record_sim_result",
            expected_seq=board_seq,
            **output.model_dump(),
        )
        return SandboxResult(
            proposal=proposal,
            duration_ms=round((time.monotonic() - started) * 1000),
        )
