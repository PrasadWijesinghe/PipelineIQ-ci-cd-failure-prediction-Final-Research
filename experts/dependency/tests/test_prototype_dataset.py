from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from dependency_expert.prototype_dataset import (
    load_repositories,
    load_repository_group,
    read_existing_data,
    validate_repository_names,
)


def test_validate_repository_names_dedups_and_rejects_invalid() -> None:
    assert validate_repository_names(["org/a", "org/b", "org/a"], "test") == ["org/a", "org/b"]
    with pytest.raises(ValueError, match="invalid owner/repo"):
        validate_repository_names(["not-a-repo"], "test")


def test_load_repositories_filters_enabled_and_validates(tmp_path: Path) -> None:
    cfg = tmp_path / "dependency.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "member": "dependency",
                "repos": [
                    {"full_name": "org/active", "enabled": True},
                    {"full_name": "org/disabled", "enabled": False},
                    {"full_name": "org/default-on"},
                ],
            }
        ),
        encoding="utf-8",
    )
    assert load_repositories(cfg) == ["org/active", "org/default-on"]

    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump({"member": "other", "repos": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="Dependency repo configuration"):
        load_repositories(bad)


def test_load_repository_group_valid_and_unknown(tmp_path: Path) -> None:
    groups = tmp_path / "groups.yaml"
    groups.write_text(
        yaml.safe_dump({"groups": {"core": ["org/a", "org/b"], "empty": []}}),
        encoding="utf-8",
    )
    assert load_repository_group(groups, "core") == ["org/a", "org/b"]
    with pytest.raises(ValueError, match="unknown or empty"):
        load_repository_group(groups, "missing")
    with pytest.raises(ValueError, match="unknown or empty"):
        load_repository_group(groups, "empty")


def test_read_existing_data_missing_valid_and_invalid(tmp_path: Path) -> None:
    missing = tmp_path / "none.json"
    assert read_existing_data(missing) == ([], set())

    valid = tmp_path / "runs.json"
    valid.write_text(
        json.dumps([{"repository": "org/a", "run_id": 101, "attempt": 2}]),
        encoding="utf-8",
    )
    rows, keys = read_existing_data(valid)
    assert len(rows) == 1
    assert keys == {("org/a", "101", 2)}

    invalid = tmp_path / "bad.json"
    invalid.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
    with pytest.raises(ValueError, match="JSON array"):
        read_existing_data(invalid)
