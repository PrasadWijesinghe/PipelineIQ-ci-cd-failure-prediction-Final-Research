from __future__ import annotations

import pytest
from dependency_expert.features.log_features import (
    LOG_FEATURE_COLUMNS,
    extract_sanitized_log_features,
)


def test_clean_log_returns_all_expected_columns_false() -> None:
    feats = extract_sanitized_log_features("Build succeeded with zero issues.")
    assert tuple(feats.keys()) == LOG_FEATURE_COLUMNS
    assert not any(feats.values())


def test_install_error_requires_both_context_and_failure() -> None:
    context_only = extract_sanitized_log_features("Running npm ci in workspace")
    assert context_only["has_install_error"] is False

    both = extract_sanitized_log_features(
        "npm error code ERESOLVE unable to resolve dependency tree"
    )
    assert both["has_install_error"] is True
    assert both["has_peer_dependency_conflict"] is True


@pytest.mark.parametrize(
    ("log_text", "expected_flag"),
    [
        ("AssertionError: expected 1 to equal 2", "has_test_failure"),
        ("Coverage below threshold for statements", "has_coverage_error"),
        ("error TS2322: Type string is not assignable to number", "has_lint_type_error"),
    ],
)
def test_composite_test_coverage_lint_flag(log_text: str, expected_flag: str) -> None:
    feats = extract_sanitized_log_features(log_text)
    assert feats[expected_flag] is True
    assert feats["has_test_coverage_lint_error"] is True


@pytest.mark.parametrize(
    ("log_text", "expected_flag"),
    [
        ("Error: MODULE_NOT_FOUND cannot find module 'express'", "has_missing_module"),
        ("Resource not accessible by integration (HTTP 403)", "has_ci_permission_error"),
        ("Fetch failed: ECONNRESET socket hang up", "has_external_network_error"),
        ("npm WARN EBADENGINE Unsupported engine", "has_unsupported_engine"),
        ("node-gyp ERR! rebuild failed for native binding", "has_missing_native_binding"),
        ("pnpm cache is not found for key", "has_package_manager_cache_miss"),
        ("npm ERR! code EINTEGRITY checksum mismatch", "has_package_integrity_error"),
        ("failed to run postinstall script", "has_build_or_lifecycle_error"),
    ],
)
def test_individual_log_indicator_flags(log_text: str, expected_flag: str) -> None:
    feats = extract_sanitized_log_features(log_text)
    assert feats[expected_flag] is True
