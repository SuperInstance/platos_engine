import re
from pathlib import Path

import yaml

from platos_engine.cli import main
from platos_engine.config import load_config

ROOT = Path(__file__).resolve().parents[1]


def test_compose_simulation_security_configuration() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    sandbox = compose["services"]["sim-sandbox"]
    assert sandbox["container_name"] == "sim-sandbox"
    assert sandbox["network_mode"] == "none"
    assert sandbox["read_only"] is True
    assert sandbox["user"] == "65532:65532"
    assert sandbox["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in sandbox["security_opt"]
    assert sandbox["pids_limit"] > 0
    assert sandbox["mem_limit"]
    assert sandbox["cpus"] > 0
    tmpfs = sandbox["tmpfs"][0]
    assert "noexec" in tmpfs
    assert "nosuid" in tmpfs
    assert "nodev" in tmpfs
    inference = compose["services"]["inference"]
    assert "--enable-radix-cache" in inference["command"]
    assert "SGLANG_IMAGE" in inference["image"]


def test_thor_configuration_uses_character_and_script_limits() -> None:
    config = load_config(ROOT / "configs/thor_128gb.yaml", {})
    local = config["local_inference"]
    assert local["prefix_cache"]["max_state_diff_chars"] == 12000
    assert "max_state_diff_tokens" not in local["prefix_cache"]
    assert config["simulation"]["max_script_bytes"] == 16000
    assert config["simulation"]["allow_network"] is False
    assert config["cloud_escalation"]["enabled"] is False


def test_the_shipped_configuration_keeps_the_freshness_rule_on() -> None:
    """The transports rely on the core refusing a proposal with no sequence.

    The rule is configurable, and the transports do not enforce it themselves:
    the core owns it and answers for it. A deployment that relaxed it would
    let a proposal commit without saying which board sequence it was based
    on, so the shipped configuration is checked here.
    """
    config = load_config(ROOT / "configs/thor_128gb.yaml", {})
    assert config["gatekeeper"]["require_expected_seq"] is True


def test_makefile_uses_one_explicit_python_interpreter() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "$(PYTHON) -m pytest -q" in makefile
    assert "$(PYTHON) -m ruff check ." in makefile
    assert "$(PYTHON) -m platos_engine" in makefile


def test_ci_actions_are_pinned_to_full_commit_shas() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    uses = re.findall(r"uses:\s*([^\s]+)", workflow)
    assert uses
    assert all(re.search(r"@[0-9a-f]{40}$", action) for action in uses)
    assert 'python-version: ["3.11", "3.12"]' in workflow


def test_cli_check_validates_without_model_requests(capsys) -> None:
    result = main(
        [
            "--config",
            str(ROOT / "configs/thor_128gb.yaml"),
            "--env-file",
            str(ROOT / ".env.example"),
            "--check",
        ]
    )
    captured = capsys.readouterr()
    assert result == 0
    assert "Config valid" in captured.out
    assert "cache hits are not measured" in captured.out
    assert "CLOUD_API_KEY" not in captured.out
    assert captured.err == ""
