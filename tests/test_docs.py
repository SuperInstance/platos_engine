import re
from pathlib import Path

import pytest

from platos_engine.prompts import PromptFactory

ROOT = Path(__file__).resolve().parents[1]


def test_local_markdown_links_resolve() -> None:
    documents = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
    missing = []
    for document in documents:
        text = document.read_text(encoding="utf-8")
        for target in re.findall(r"\[[^]]+\]\(([^)]+)\)", text):
            if "://" in target or target.startswith("#"):
                continue
            path = target.split("#", 1)[0]
            if path and not (document.parent / path).resolve().exists():
                missing.append((document.name, target))
    assert missing == []


def test_public_docs_do_not_contain_placeholder_secrets() -> None:
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "CLOUD_API_KEY=\n" in env_example
    assert "sk-your" not in env_example
    assert "not-a-real-key" not in env_example


def test_prompt_factory_rejects_tiny_projection_limit() -> None:
    with pytest.raises(ValueError, match="at least 128"):
        PromptFactory(max_state_chars=127)
