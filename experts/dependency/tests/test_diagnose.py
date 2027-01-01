"""Tests for dependency_expert.diagnose (D7)."""

from __future__ import annotations

from uuid import uuid4

from dependency_expert.diagnose import diagnose

from shared.contracts import Expert, FailedStep, FailureCategory, RoutedFailure


def _make_failure(log_excerpt: str) -> RoutedFailure:
    return RoutedFailure(
        failure_id=uuid4(),
        repo={"owner": "o", "name": "r"},
        run_id=1,
        run_attempt=1,
        job_id=10,
        job_name="build",
        workflow_path=".github/workflows/ci.yml",
        head_sha="a" * 40,
        log_ref="logs/missing.txt",
        log_excerpt=log_excerpt,
        failed_steps=[FailedStep(name="install", number=1, conclusion="failure")],
        predicted_category=Expert.DEPENDENCY,
        routing_confidence=0.95,
        sent_to=[Expert.DEPENDENCY],
    )


def test_diagnose_peer_dependency_conflict_uses_template_fallback(monkeypatch) -> None:
    monkeypatch.delenv("LLM_GATEWAY_URL", raising=False)
    failure = _make_failure(
        "npm ERR! code ERESOLVE\nnpm ERR! ERESOLVE unable to resolve dependency tree"
    )
    result = diagnose(failure)

    assert result.status == "diagnosed"
    assert result.expert == Expert.DEPENDENCY
    assert result.details.kind == "version_conflict"
    assert result.confidence > 0.0
    assert result.evidence
    assert result.remediation.steps


def test_diagnose_non_dependency_log_is_misrouted() -> None:
    failure = _make_failure("pytest: 3 passed in 0.4s")
    result = diagnose(failure)

    assert result.status == "misrouted"
    assert result.suggested_category == FailureCategory.BUILD
    assert result.details.kind == "other"