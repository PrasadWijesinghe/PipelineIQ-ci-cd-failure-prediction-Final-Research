"""Post-failure diagnosis (D7): 14-flag classifier, evidence extraction, KB RAG, and LLM gateway."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from shared.contracts import (
    DependencyDetails,
    Diagnosis,
    EvidenceLine,
    Remediation,
    RoutedFailure,
)

from .config import EXPERT
from .features.log_features import extract_sanitized_log_features
from .rag.gateway import GatewayUnavailable, complete
from .rag.kb import retrieve_for_failure

logger = logging.getLogger(__name__)

_PROMPT_PATH = Path(__file__).resolve().parent / "rag" / "prompts" / "diagnose.md"
_PROMPT_VERSION = "dep-diagnose-v1"
_LLM_TIMEOUT_SECONDS = 15.0
_MAX_EVIDENCE_CHARS = 1_000
_MAX_EVIDENCE_LINES = 3

_DEPENDENCY_FLAGS = (
    "has_peer_dependency_conflict",
    "has_unsupported_engine",
    "has_missing_native_binding",
    "has_package_integrity_error",
    "has_missing_module",
    "has_install_error",
    "has_build_or_lifecycle_error",
)

_EVIDENCE_RE = re.compile(
    r"ERR_PNPM_|ERESOLVE|ELOCKVERIFY|ETARGET|E404|ENOVERSIONS|EBADENGINE|"
    r"EINTEGRITY|MODULE_NOT_FOUND|Cannot find module|peer dep|native|"
    r"node-gyp|lockfile|unsupported engine|npm error|npm err!|yarn error|"
    r"pnpm error|lifecycle",
    re.IGNORECASE,
)

_DIAGNOSIS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "kind",
        "root_cause",
        "confidence",
        "remediation_summary",
        "remediation_steps",
        "cites_case_ids",
    ],
    "properties": {
        "kind": {
            "type": "string",
            "enum": [
                "peer_conflict",
                "lockfile_mismatch",
                "missing_package",
                "engine_mismatch",
                "native_binding",
                "integrity_error",
                "lifecycle_error",
                "other",
            ],
        },
        "root_cause": {"type": "string"},
        "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "remediation_summary": {"type": "string"},
        "remediation_steps": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 4,
        },
        "cites_case_ids": {"type": "array", "items": {"type": "string"}},
    },
}

_TEMPLATE_BY_KIND: dict[str, tuple[str, str, list[str]]] = {
    "peer_conflict": (
        "Dependency installation failed due to a conflicting peer dependency tree.",
        "Resolve the conflicting peer dependency versions and regenerate the lockfile.",
        [
            "Inspect the conflicting package versions reported in the ERESOLVE/peer error.",
            (
                "Align the dependency version or add an explicit "
                "overrides/resolutions entry in package.json."
            ),
            "Regenerate the lockfile locally and re-run CI with a frozen install.",
        ],
    ),
    "engine_mismatch": (
        "One or more packages require a different Node.js or package manager engine version.",
        "Match the CI Node.js/package-manager version to the declared engines constraint.",
        [
            "Check package.json `engines` and the failing dependency's engine requirement.",
            "Update the GitHub Actions workflow Node.js version or pin via .nvmrc.",
            "Re-run the CI workflow after updating the runtime version.",
        ],
    ),
    "native_binding": (
        "A native addon or platform-specific binary binding failed to install or load.",
        "Ensure build tools and the target OS/Node ABI match the native dependency.",
        [
            (
                "Verify whether the failing package provides prebuilt binaries "
                "for this runner OS and Node major."
            ),
            "Upgrade the package or install required system build tooling (python3/make/g++).",
            "Clear cached node_modules/package cache and retry the install.",
        ],
    ),
    "integrity_error": (
        "Package integrity verification failed during installation.",
        "Refresh the affected lockfile entry and clear the package manager cache.",
        [
            "Delete the corrupted cache entry or invalidate the CI cache key.",
            "Regenerate the lockfile entry for the failing package from the registry.",
            "Verify no mirror/proxy is modifying tarball responses.",
        ],
    ),
    "missing_package": (
        "Runtime or build step failed because a required module or package could not be found.",
        "Declare the missing dependency explicitly in package.json and update the lockfile.",
        [
            "Identify the missing module name from the stack trace or error line.",
            "Add the package to dependencies/devDependencies in package.json.",
            "Update the lockfile and confirm clean installation with npm ci / frozen install.",
        ],
    ),
    "lifecycle_error": (
        "A package install or build lifecycle script exited with a failure.",
        (
            "Inspect the failing lifecycle script and satisfy its "
            "runtime or environment prerequisites."
        ),
        [
            "Review the preinstall/install/postinstall/prepare script output in the full log.",
            (
                "Ensure required environment variables, Node version, and "
                "build dependencies are present."
            ),
            "Reproduce the failing script locally with the same Node.js version.",
        ],
    ),
    "lockfile_mismatch": (
        (
            "The lockfile appears out of sync with package.json or "
            "could not be resolved during install."
        ),
        "Regenerate the lockfile to synchronize with package.json and commit the update.",
        [
            "Run the package manager install locally to sync package.json and the lockfile.",
            "Commit the updated lockfile and verify no duplicate lockfiles exist.",
            "Re-run CI with frozen lockfile enforcement.",
        ],
    ),
    "other": (
        "Dependency-related failure detected from sanitized CI log indicators.",
        "Inspect the cited error lines and verify manifest, lockfile, and Node.js alignment.",
        [
            "Review the cited log lines and the full sanitized job log.",
            "Verify recent package.json, lockfile, and Node.js workflow changes.",
        ],
    ),
}

_CONTRACT_KIND_MAP: dict[str, str] = {
    "peer_conflict": "version_conflict",
    "version_conflict": "version_conflict",
    "lockfile_mismatch": "lockfile_mismatch",
    "engine_mismatch": "node_incompatibility",
    "node_incompatibility": "node_incompatibility",
    "missing_package": "missing_package",
    "native_binding": "other",
    "integrity_error": "other",
    "lifecycle_error": "other",
    "other": "other",
}


@lru_cache(maxsize=1)
def _load_system_prompt() -> str:
    if _PROMPT_PATH.exists():
        return _PROMPT_PATH.read_text(encoding="utf-8").strip()
    return (
        "You are the PipelineIQ Dependency & Runtime Failure Expert. "
        "Return a grounded JSON diagnosis using only the provided evidence."
    )


def _read_log_text(failure: RoutedFailure) -> str:
    """Read full sanitized log from DATA_DIR/<log_ref> when available, else log_excerpt."""
    data_dir = os.environ.get("DATA_DIR", "").strip()
    log_ref = getattr(failure, "log_ref", None)
    if data_dir and log_ref:
        candidate = Path(data_dir) / str(log_ref)
        if candidate.is_file():
            try:
                return candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                logger.warning("failed to read log_ref=%s; falling back to excerpt", log_ref)
    return failure.log_excerpt or ""


def _infer_kind(flags: dict[str, bool], log_text: str) -> str:
    """Map 14 boolean log features to a DependencyDetails kind."""
    if flags.get("has_peer_dependency_conflict"):
        return "peer_conflict"
    if flags.get("has_unsupported_engine"):
        return "engine_mismatch"
    if flags.get("has_missing_native_binding"):
        return "native_binding"
    if flags.get("has_package_integrity_error"):
        return "integrity_error"
    if flags.get("has_missing_module"):
        return "missing_package"
    if flags.get("has_build_or_lifecycle_error"):
        return "lifecycle_error"
    if flags.get("has_install_error"):
        if "lockfile" in log_text.lower() or "elockverify" in log_text.lower():
            return "lockfile_mismatch"
        return "other"
    return "other"


def _extract_evidence(failure: RoutedFailure, log_text: str) -> list[EvidenceLine]:
    """Select up to 3 high-signal evidence lines, falling back to last line or step name."""
    lines = [line.strip() for line in log_text.splitlines() if line.strip()]
    matched = [line for line in lines if _EVIDENCE_RE.search(line)]
    chosen = matched[:_MAX_EVIDENCE_LINES] if matched else lines[-1:]
    if not chosen:
        chosen = [f"failed step: {failure.failed_steps[0].name}"]
    return [EvidenceLine(source="log", text=line[:_MAX_EVIDENCE_CHARS]) for line in chosen]


def _suggest_category(flags: dict[str, bool]) -> str:
    """Suggest the target expert category when misrouted."""
    if flags.get("has_ci_permission_error") or flags.get("has_external_network_error"):
        return "infra"
    if (
        flags.get("has_test_failure")
        or flags.get("has_coverage_error")
        or flags.get("has_test_coverage_lint_error")
    ):
        return "test"
    return "build"


def diagnose(failure: RoutedFailure) -> Diagnosis:
    """Turn a RoutedFailure into a grounded Diagnosis (or misrouted when no dep flag fires)."""
    started = time.perf_counter()
    log_text = _read_log_text(failure)
    flags = extract_sanitized_log_features(log_text)
    active_dep_flags = [name for name in _DEPENDENCY_FLAGS if flags.get(name)]
    evidence = _extract_evidence(failure, log_text)

    if not active_dep_flags:
        return Diagnosis(
            failure_id=failure.failure_id,
            expert=EXPERT,
            status="misrouted",
            suggested_category=_suggest_category(flags),
            root_cause="No Node.js dependency or runtime failure indicators detected in the log.",
            confidence=0.8,
            evidence=evidence,
            retrieved_cases=[],
            remediation=Remediation(
                summary="Route this failure to another expert (build, testing, or infra)."
            ),
            details=DependencyDetails(kind="other"),
            latency_ms=int((time.perf_counter() - started) * 1000),
        )

    hits = retrieve_for_failure(failure, [ev.text for ev in evidence])
    retrieved_cases: list[Any] = []
    allowed_ids = {h.case_id for h in hits}

    kind = _infer_kind(flags, log_text)
    root_cause, summary, steps = _TEMPLATE_BY_KIND[kind]
    confidence = 0.65
    cited_ids: list[str] = []

    user_payload = {
        "failed_steps": [step.name for step in failure.failed_steps],
        "detected_flags": active_dep_flags,
        "evidence_lines": [ev.text for ev in evidence],
        "retrieved_cases": [
            {
                "case_id": h.case_id,
                "kind": h.kind,
                "failure_summary": h.failure_summary,
                "fix_summary": h.fix_summary,
            }
            for h in hits
        ],
    }
    messages = [
        {"role": "system", "content": _load_system_prompt()},
        {"role": "user", "content": json.dumps(user_payload)},
    ]

    try:
        reply = complete(
            messages=messages,
            json_schema=_DIAGNOSIS_SCHEMA,
            prompt_version=_PROMPT_VERSION,
            timeout_seconds=_LLM_TIMEOUT_SECONDS,
        )
        out = reply.output
        kind = str(out.get("kind", kind))
        root_cause = str(out.get("root_cause", root_cause))[:500]
        confidence = max(0.0, min(1.0, float(out.get("confidence", confidence))))
        summary = str(out.get("remediation_summary", summary))[:500]
        raw_steps = out.get("remediation_steps")
        if isinstance(raw_steps, list) and raw_steps:
            steps = [str(s) for s in raw_steps[:4]]
        raw_cites = out.get("cites_case_ids")
        if isinstance(raw_cites, list):
            cited_ids = [str(cid) for cid in raw_cites if str(cid) in allowed_ids]
    except GatewayUnavailable as exc:
        logger.info("LLM gateway unavailable (%s); using deterministic template", exc.reason)

    return Diagnosis(
        failure_id=failure.failure_id,
        expert=EXPERT,
        status="diagnosed",
        root_cause=root_cause,
        confidence=confidence,
        evidence=evidence,
        retrieved_cases=retrieved_cases,
        remediation=Remediation(summary=summary, steps=steps, cites_case_ids=cited_ids),
        details=DependencyDetails(kind=_CONTRACT_KIND_MAP.get(kind, "other")),
        latency_ms=int((time.perf_counter() - started) * 1000),
    )