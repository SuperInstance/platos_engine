import os
from pathlib import Path

import pytest

from platos_engine.config import load_config, load_env_file


def test_config_expands_nested_values_and_defaults(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "root:\n"
        "  endpoint: '${PRESENT:-http://default}'\n"
        "  values:\n"
        "    - '${MISSING:-fallback}'\n"
        "    - '${EMPTY:-empty-fallback}'\n",
        encoding="utf-8",
    )
    config = load_config(path, {"PRESENT": "http://present", "EMPTY": ""})
    assert config == {
        "root": {
            "endpoint": "http://present",
            "values": ["fallback", "empty-fallback"],
        }
    }


def test_config_rejects_non_mapping_root(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("- not\n- a\n- mapping\n", encoding="utf-8")
    with pytest.raises(ValueError, match="root must be a mapping"):
        load_config(path)


def test_env_file_loads_quotes_comments_and_preserves_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / ".env"
    path.write_text(
        "# comment\n"
        "export PLATOS_TEST_ONE='two words'\n"
        'PLATOS_TEST_TWO="value # retained"\n'
        "PLATOS_TEST_THREE=plain # discarded\n"
        "PLATOS_TEST_EXISTING=new\n",
        encoding="utf-8",
    )
    for key in (
        "PLATOS_TEST_ONE",
        "PLATOS_TEST_TWO",
        "PLATOS_TEST_THREE",
        "PLATOS_TEST_EXISTING",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PLATOS_TEST_EXISTING", "old")
    assert load_env_file(path, required=True) == 3
    assert os.environ["PLATOS_TEST_ONE"] == "two words"
    assert os.environ["PLATOS_TEST_TWO"] == "value # retained"
    assert os.environ["PLATOS_TEST_THREE"] == "plain"
    assert os.environ["PLATOS_TEST_EXISTING"] == "old"
    assert load_env_file(tmp_path / "missing") == 0
    with pytest.raises(FileNotFoundError):
        load_env_file(tmp_path / "missing", required=True)


def test_env_file_rejects_invalid_lines(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text("not an assignment\n", encoding="utf-8")
    with pytest.raises(ValueError, match="expected KEY=VALUE"):
        load_env_file(path)
