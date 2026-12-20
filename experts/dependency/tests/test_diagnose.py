from __future__ import annotations

import json
from pathlib import Path

from dependency_expert.config import EXPERT
from dependency_expert.diagnose import (
    STUB_CONFIDENCE,
    STUB_REMEDIATION,
    STUB_ROOT_CAUSE,
    _evidence_text,
    diagnose,
)

from shared.contracts import Diagnosis, RoutedFailure

FIXTURES = Path(__file__).parent / "fixtures"


def _load_failure(**updates: object) -> RoutedFailure:
    raw = json.loads((FIXTURES / "routed_failure.json").read_text(encoding="utf-8"))
    raw.update(updates)
    return RoutedFailure.model_validate(raw)


def test_evidence_text_uses_last_non_empty_line() -> None:
    failure = _load_failure(log_excerpt="line 1\n\n  npm ERR! ERESOLVE  \n   \n")
    assert _evidence_text(failure) == "npm ERR! ERESOLVE"


def test_evidence_text_falls_back_to_failed_step_when_log_empty() -> None:
    failure = _load_failure(log_excerpt="   \n\t\n")
    expected = f"failed step: {failure.failed_steps[0].name}"
    assert _evidence_text(failure) == expected


def test_evidence_text_truncates_to_contract_limit() -> None:
    failure = _load_failure(log_excerpt="x" * 1500)
    assert len(_evidence_text(failure)) == 1000


def test_diagnose_returns_valid_stub_diagnosis() -> None:
    failure = _load_failure(log_excerpt="first\nfinal error line\n")
    result = diagnose(failure)

    assert isinstance(result, Diagnosis)
    assert result.failure_id == failure.failure_id
    assert result.expert == EXPERT
    assert result.status == "diagnosed"
    assert result.root_cause == STUB_ROOT_CAUSE
    assert result.confidence == STUB_CONFIDENCE
    assert result.remediation is not None
    assert result.remediation.summary == STUB_REMEDIATION
    assert len(result.evidence) == 1
    assert result.evidence[0].source == "log"
    assert result.evidence[0].text == "final error line"
    assert result.retrieved_cases == []
    assert result.latency_ms >= 0
