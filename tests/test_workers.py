import asyncio
import json

import pytest

import platos_engine.workers.sandbox as sandbox_module
from platos_engine.inference import InferenceError
from platos_engine.state import Blackboard, DeltaSource
from platos_engine.workers.cloud import CloudWorker
from platos_engine.workers.common import ModelDelta
from platos_engine.workers.fanout import FanoutRole, FanoutWorker
from platos_engine.workers.local import LocalResponder
from platos_engine.workers.sandbox import SandboxError, SandboxWorker

ROLES = [
    FanoutRole(name="skeptic", prompt="Find risks."),
    FanoutRole(name="builder", prompt="Build a solution."),
    FanoutRole(name="systems", prompt="Check systems constraints."),
    FanoutRole(name="verifier", prompt="Verify the result."),
]


class ConcurrentClient:
    def __init__(self) -> None:
        self.calls = []
        self.started = 0
        self.all_started = asyncio.Event()
        self.release = asyncio.Event()

    async def complete_model(self, messages, model_type, **kwargs):
        self.calls.append((messages, model_type, kwargs))
        self.started += 1
        if self.started == len(ROLES):
            self.all_started.set()
        await self.release.wait()
        role = messages[1]["content"]
        return ModelDelta(op="set_fact", key=f"fact-{len(self.calls)}", value=role)


async def test_fanout_branches_are_concurrent_and_share_exact_context(
    board: Blackboard,
) -> None:
    client = ConcurrentClient()
    worker = FanoutWorker(client, ROLES)
    task = asyncio.create_task(worker.propose("Compare designs", board))
    await asyncio.wait_for(client.all_started.wait(), timeout=1)
    assert not task.done()
    client.release.set()
    outcome = await asyncio.wait_for(task, timeout=1)

    assert len(outcome.proposals) == 4
    assert not outcome.failures
    contexts = [call[0][0]["content"] for call in client.calls]
    assert len(set(contexts)) == 1
    assert len({call[0][1]["content"] for call in client.calls}) == 4
    assert contexts[0].startswith(board.mission.render_prefix())
    assert all(
        proposal.expected_seq == board.seq and proposal.source == DeltaSource.FANOUT
        for proposal in outcome.proposals
    )


class PartialFailureClient:
    def __init__(self) -> None:
        self.api_key = None

    async def complete_model(self, messages, model_type, **kwargs):
        if messages[1]["content"] == "Build a solution.":
            raise InferenceError("controlled branch failure")
        role_index = next(
            index for index, role in enumerate(ROLES) if role.prompt == messages[1]["content"]
        )
        return ModelDelta(op="set_fact", key=f"branch-{role_index}", value="ok")


async def test_fanout_preserves_partial_results_and_failures(board: Blackboard) -> None:
    outcome = await FanoutWorker(PartialFailureClient(), ROLES).propose("turn", board)
    assert len(outcome.proposals) == 3
    assert len(outcome.failures) == 1
    assert outcome.failures[0].role == "builder"
    assert "controlled branch failure" in outcome.failures[0].error


class CloudClient:
    def __init__(self, api_key: str | None = "key") -> None:
        self.api_key = api_key
        self.messages = None

    async def complete_model(self, messages, model_type, **kwargs):
        self.messages = messages
        return ModelDelta(op="set_fact", key="cloud_fact", value={"answer": 42})


async def test_cloud_worker_assigns_local_provenance_and_freshness(
    board: Blackboard,
) -> None:
    board.seq = 7
    client = CloudClient()
    worker = CloudWorker(client)
    proposal = await worker.propose("Need evidence", board)
    assert proposal.source == DeltaSource.CLOUD
    assert proposal.agent_id == "cloud-1"
    assert proposal.expected_seq == 7
    assert client.messages[0]["content"].startswith(board.mission.render_prefix())


async def test_cloud_worker_requires_configured_key(board: Blackboard) -> None:
    with pytest.raises(InferenceError, match="CLOUD_API_KEY"):
        await CloudWorker(CloudClient(api_key=None)).propose("turn", board)


class TextClient:
    async def complete(self, messages, **kwargs):
        assert "Do not invent worker results" in messages[0]["content"]
        return "A direct answer."


async def test_local_responder_returns_model_text(board: Blackboard) -> None:
    assert await LocalResponder(TextClient()).respond("question", board) == "A direct answer."


class FakeStdin:
    def __init__(self) -> None:
        self.data = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        self.closed = True


class FakeProcess:
    def __init__(
        self,
        *,
        stdout: bytes = b"",
        stderr: bytes = b"",
        returncode: int = 0,
        delay: float = 0,
    ) -> None:
        self.stdin = FakeStdin()
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdout.feed_data(stdout)
        self.stderr.feed_data(stderr)
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.exit_code = returncode
        self.returncode = None
        self.delay = delay
        self.finished = asyncio.Event()
        self.killed = False

    async def wait(self) -> int:
        if self.delay:
            await asyncio.sleep(self.delay)
        if not self.finished.is_set():
            self.returncode = self.exit_code
            self.finished.set()
        await self.finished.wait()
        assert self.returncode is not None
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self.finished.set()


def install_process(monkeypatch: pytest.MonkeyPatch, process: FakeProcess) -> dict:
    captured = {}

    async def create(*argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return process

    monkeypatch.setattr(sandbox_module.asyncio, "create_subprocess_exec", create)
    return captured


async def test_sandbox_returns_structured_simulation_delta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = FakeProcess(
        stdout=json.dumps(
            {"key": "area", "value": {"square_m": 12}, "confidence": 0.99}
        ).encode()
    )
    captured = install_process(monkeypatch, process)
    result = await SandboxWorker().run("print('not executed by test double')", 5)
    assert result.proposal.source == DeltaSource.SIMULATION
    assert result.proposal.op == "record_sim_result"
    assert result.proposal.expected_seq == 5
    assert result.proposal.value == {"square_m": 12}
    assert captured["argv"] == (
        "docker",
        "exec",
        "-i",
        "sim-sandbox",
        "python3",
        "-I",
        "-S",
        "-",
    )
    assert "shell" not in captured["kwargs"]
    assert bytes(process.stdin.data) == b"print('not executed by test double')"


@pytest.mark.parametrize(
    ("process_kwargs", "message"),
    [
        ({"stdout": b"not json"}, "schema-valid JSON"),
        ({"stdout": b'{"key":"x"}'}, "schema-valid JSON"),
        ({"stdout": b'{"key":"x","value":1}', "returncode": 2}, "status 2"),
        ({"stdout": b'{"key":"x","value":1}' + b" " * 50}, "byte limit"),
        ({"stderr": b"e" * 50}, "byte limit"),
    ],
)
async def test_sandbox_rejects_bad_output_status_and_caps(
    monkeypatch: pytest.MonkeyPatch, process_kwargs: dict, message: str
) -> None:
    process = FakeProcess(**process_kwargs)
    install_process(monkeypatch, process)
    with pytest.raises(SandboxError, match=message):
        await SandboxWorker(max_stdout_bytes=32).run("script", 0)


async def test_sandbox_timeout_kills_only_host_client_and_reports_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = FakeProcess(delay=10)
    install_process(monkeypatch, process)
    with pytest.raises(SandboxError, match="descendant cleanup is unverified"):
        await SandboxWorker(exec_timeout_sec=0.01).run("script", 0)
    assert process.killed


@pytest.mark.parametrize("script", ["", "x" * 100, "bad\x00script"])
async def test_sandbox_rejects_invalid_script_before_starting_process(
    script: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    async def create(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("process should not start")

    monkeypatch.setattr(sandbox_module.asyncio, "create_subprocess_exec", create)
    with pytest.raises(SandboxError):
        await SandboxWorker(max_script_bytes=20).run(script, 0)
    assert not called


async def test_sandbox_has_no_host_python_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unavailable(*args, **kwargs):
        raise FileNotFoundError("docker missing")

    monkeypatch.setattr(sandbox_module.asyncio, "create_subprocess_exec", unavailable)
    with pytest.raises(SandboxError, match="Docker simulation runtime is unavailable"):
        await SandboxWorker().run("raise Exception('must not execute on host')", 0)


def test_sandbox_rejects_network_and_invalid_configuration() -> None:
    with pytest.raises(ValueError, match="networked"):
        SandboxWorker(allow_network=True)
    with pytest.raises(ValueError, match="container"):
        SandboxWorker(container_name="bad;command")
    with pytest.raises(ValueError, match="positive"):
        SandboxWorker(exec_timeout_sec=0)
