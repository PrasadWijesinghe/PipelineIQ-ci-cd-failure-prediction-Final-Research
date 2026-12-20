from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from dependency_expert.dataset.cli import _day, _load_overrides, build_parser


def test_day_parses_utc_midnight_and_rejects_invalid() -> None:
    assert _day("2026-07-15") == datetime(2026, 7, 15, 0, 0, tzinfo=UTC)
    with pytest.raises(argparse.ArgumentTypeError, match="not a date"):
        _day("15-07-2026")


def test_load_overrides_normalizes_and_validates(tmp_path: Path) -> None:
    ok_file = tmp_path / "overrides.json"
    ok_file.write_text(
        json.dumps(
            [
                {"repository": "  Org/Repo-A ", "run_id": 10, "label": "Dependency_Failure"},
                {"repo": "org/repo-b", "run_id": 20, "attempt": 2, "label": "OTHER_FAILURE"},
            ]
        ),
        encoding="utf-8",
    )
    loaded = _load_overrides(ok_file)
    assert loaded == {
        ("org/repo-a", 10, 1): "dependency_failure",
        ("org/repo-b", 20, 2): "other_failure",
    }

    bad_root = tmp_path / "bad_root.json"
    bad_root.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
    with pytest.raises(ValueError, match="JSON list"):
        _load_overrides(bad_root)

    bad_bool = tmp_path / "bad_bool.json"
    bad_bool.write_text(
        json.dumps([{"repository": "org/a", "run_id": True, "label": "x"}]),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing valid keys"):
        _load_overrides(bad_bool)

    bad_item = tmp_path / "bad_item.json"
    bad_item.write_text(json.dumps(["not-a-dict"]), encoding="utf-8")
    with pytest.raises(ValueError, match="not a JSON object"):
        _load_overrides(bad_item)


def test_build_parser_defaults_and_flags() -> None:
    parser = build_parser()
    defaults = parser.parse_args(["--version", "v1"])
    assert defaults.version == "v1"
    assert defaults.member == "dependency"
    assert defaults.target_mode == "all_runs"
    assert defaults.include_reruns is False
    assert defaults.only_relevant_workflows is False

    custom = parser.parse_args(
        [
            "--version",
            "v2",
            "--repo",
            "org/repo-a",
            "--target-mode",
            "failed_only",
            "--include-reruns",
            "--only-relevant-workflows",
        ]
    )
    assert custom.repo == ["org/repo-a"]
    assert custom.target_mode == "failed_only"
    assert custom.include_reruns is True
    assert custom.only_relevant_workflows is True
