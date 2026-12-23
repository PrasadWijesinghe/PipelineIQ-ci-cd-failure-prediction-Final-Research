"""Build labelling rules on real failure logs (docs/experts/build.md section 3)."""

from __future__ import annotations

from pathlib import Path

import pytest
from build_expert.labels import JobFacts, StepFacts, decide, is_build_command, to_failure_label
from build_expert.parsing import parse_job_log

from shared.contracts import FailureCategory

LOGS = Path(__file__).parent / "fixtures" / "logs"
SETUP = (
    StepFacts(1, "Set up job", "success"),
    StepFacts(2, "Run actions/checkout@v4", "success"),
    StepFacts(3, "Run actions/setup-node@v4", "success"),
)


def _job(failed_step: str | None, conclusion: str = "failure", **kw: object) -> JobFacts:
    steps = SETUP + ((StepFacts(4, failed_step, "failure"),) if failed_step else ())
    return JobFacts(
        repo="acme/acme-web",
        run_id=1,
        attempt=1,
        job_id=11,
        conclusion=conclusion,
        steps=steps,
        **kw,  # type: ignore[arg-type]
    )


def _signals(name: str):  # type: ignore[no-untyped-def]
    return parse_job_log((LOGS / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("fixture", "step", "sub", "tool"),
    [
        ("tsc_typecheck_fail.log", "Run pnpm run typecheck", "tsc", "tsc"),
        ("tsc_pretty_build_fail.log", "Run npm run build", "tsc", "tsc"),
        ("eslint_fail.log", "Run pnpm run lint", "eslint", "eslint"),
        ("eslint_max_warnings.log", "Run npm run lint:ci", "eslint", "eslint"),
        ("prettier_fail.log", "Run npm run format:check", "format", "other"),
        ("oxfmt_check_fail.log", "Run pnpm run format:check", "format", "other"),
        ("vite_build_fail.log", "Run npm run build", "bundler", "bundler"),
        ("webpack_build_fail.log", "Run npm run build:wp", "bundler", "bundler"),
        ("esbuild_fail.log", "Run npx esbuild src/main.js --bundle", "bundler", "bundler"),
    ],
)
def test_build_failures_are_claimed_with_high_confidence(
    fixture: str, step: str, sub: str, tool: str
) -> None:
    d = decide(_job(step), _signals(fixture))
    assert d.claimed
    assert (d.rule_name, d.sub_label, d.confidence, d.tool) == (
        "build_step_tool_error",
        sub,
        "high",
        tool,
    )


@pytest.mark.parametrize(
    ("fixture", "step", "rule"),
    [
        ("dependency_eresolve.log", "Run npm install", "not_build_setup_step"),
        ("dependency_eresolve.log", "Install", "not_build_setup_step"),
        ("dependency_eresolve.log", "Resolve packages", "not_build_dependency"),
        ("heap_oom_build.log", "Run npm run build", "not_build_resource"),
        ("vitest_test_fail.log", "Run pnpm exec vitest run", "not_build_test_failure"),
    ],
)
def test_other_categories_are_not_claimed(fixture: str, step: str, rule: str) -> None:
    d = decide(_job(step), _signals(fixture))
    assert not d.claimed
    assert d.rule_name == rule


def test_tool_error_in_a_step_that_is_not_a_build_step_is_medium() -> None:
    d = decide(_job("Run ./scripts/ci.sh"), _signals("eslint_fail.log"))
    assert d.claimed and d.rule_name == "build_step_tool_error"  # the log's title is the command
    renamed = _signals("eslint_fail.log")
    renamed.failed_steps[0].title = "./scripts/ci.sh"
    d2 = decide(_job("Run ./scripts/ci.sh"), renamed)
    assert (d2.rule_name, d2.confidence) == ("tool_error_other_step", "medium")


def test_build_step_without_a_known_tool_is_build_other() -> None:
    signals = parse_job_log(
        "2026-10-14T10:00:00.0000000Z ##[group]Run npm run build\n"
        "2026-10-14T10:00:00.0000000Z npm run build\n"
        "2026-10-14T10:00:00.0000000Z ##[endgroup]\n"
        "2026-10-14T10:00:01.0000000Z Error: custom codegen script failed\n"
        "2026-10-14T10:00:01.0000000Z ##[error]Process completed with exit code 1.\n"
    )
    d = decide(_job("Run npm run build"), signals)
    assert (d.claimed, d.rule_name, d.sub_label, d.confidence) == (
        True,
        "build_step_no_signature",
        "build_other",
        "medium",
    )


def test_rerun_pass_lowers_confidence_and_adds_a_note() -> None:
    d = decide(_job("Run npm run build", passed_on_rerun=True), _signals("vite_build_fail.log"))
    assert d.claimed and d.confidence == "medium"
    assert d.notes is not None and "re-run" in d.notes


def test_no_log_uses_the_step_name_with_low_confidence() -> None:
    d = decide(_job("Run pnpm run typecheck"), None)
    assert (d.claimed, d.rule_name, d.sub_label, d.confidence) == (
        True,
        "build_step_name_only",
        "tsc",
        "low",
    )
    assert not decide(_job("Run pnpm test"), None).claimed
    assert not decide(_job(None), None).claimed


@pytest.mark.parametrize("conclusion", ["success", "cancelled", "skipped", "timed_out"])
def test_only_failures_are_considered(conclusion: str) -> None:
    d = decide(_job("Run pnpm run lint", conclusion=conclusion), _signals("eslint_fail.log"))
    assert not d.claimed


def test_log_without_exit_marker_reads_the_whole_log_with_less_trust() -> None:
    text = (LOGS / "eslint_fail.log").read_text(encoding="utf-8")
    cut = "\n".join(ln for ln in text.splitlines() if "Process completed" not in ln)
    d = decide(_job("Run pnpm run lint"), parse_job_log(cut))
    assert d.claimed and d.rule_name == "build_step_tool_error_whole_log"
    assert d.confidence == "medium"


def test_failure_label_contract() -> None:
    job = _job("Run pnpm run typecheck")
    label = to_failure_label(job, decide(job, _signals("tsc_typecheck_fail.log")))
    assert label.category is FailureCategory.BUILD
    assert label.sub_label == "tsc"
    assert label.labelled_by == "rule"
    assert label.rule_name == "build.build_step_tool_error.v2"
    assert (label.repo.full_name, label.run_id, label.job_id) == ("acme/acme-web", 1, 11)
    with pytest.raises(ValueError):
        to_failure_label(job, decide(_job("Run npm install"), None))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Run pnpm run typecheck", True),
        ("Lint", True),
        ("Build and bundle", True),
        ("Check formatting", True),
        ("Run npm run format:check", True),
        ("Run npm ci", False),
        ("Install dependencies", False),
        ("Run tests", False),
        ("Run pnpm run test:types", True),
        (None, False),
    ],
)
def test_is_build_command(text: str | None, expected: bool) -> None:
    assert is_build_command(text) is expected


def test_custom_lint_script_is_a_build_failure_without_signature() -> None:
    d = decide(_job("Run pnpm lint:framework-vocabulary"), _signals("custom_lint_script_fail.log"))
    assert d.claimed
    assert (d.rule_name, d.sub_label, d.confidence) == (
        "build_step_no_signature",
        "build_other",
        "medium",
    )


def _step_log(command: str, *output: str, exit_line: bool = True) -> str:
    """A made-up one-step log."""
    lines = [f"##[group]Run {command}", command, "##[endgroup]", *output]
    if exit_line:
        lines.append("##[error]Process completed with exit code 1.")
    return "\n".join(f"2026-12-01T10:00:00.0000000Z {x}" for x in lines) + "\n"


def _nx_table(total: int, *failed: str) -> list[str]:
    return [
        "│ Status │ Task │ Duration │ Cache Status │",
        "│   ✔    │ web:copy-assets │ 1s │ Cache Miss │",
        *[
            f"│        ✖ Failed           {task}          1s          Cache Miss     │"
            for task in failed
        ],
        "│  ✖ Dependencies failed    web:deploy     N/A      N/A         │",
        f"│ {total}      │ Failed Tasks      │ 0.1%  │ Failure Percentage │",
    ]


@pytest.mark.parametrize(
    ("line", "rule"),
    [
        (" NX   No new completed tasks after 3600 seconds.", "not_build_timeout"),
        (
            "The job running on runner X has exceeded the maximum execution time of 60 minutes.",
            "not_build_timeout",
        ),
        (
            "CI pipeline execution 1-1 cancelled. Reason: One or more workflows were cancelled.",
            "not_build_cancelled",
        ),
        (
            "CI execution '1-1-linux' failed. Reason: One or more workflows were cancelled.",
            "not_build_cancelled",
        ),
        (
            "CI execution '1-1-linux' failed. Reason: A command was issued to stop all agents.",
            "not_build_cancelled",
        ),
        ("HttpError: API rate limit exceeded for installation.", "not_build_rate_limit"),
    ],
)
def test_stopped_runs_are_not_build_failures(line: str, rule: str) -> None:
    d = decide(_job("Run npm run build"), parse_job_log(_step_log("npm run build", line)))
    assert (d.claimed, d.rule_name) == (False, rule)


def test_step_timeout_without_an_exit_marker_is_not_a_build_failure() -> None:
    line = "##[error]The action 'Lint and build' has timed out after 100 minutes."
    log = _step_log("npm run build", line, exit_line=False)
    d = decide(_job("Lint and build"), parse_job_log(log))
    assert (d.claimed, d.rule_name) == (False, "not_build_timeout")


def test_a_tool_error_in_a_cancelled_step_is_still_claimed() -> None:
    log = _step_log(
        "npm run build",
        "src/a.ts(1,2): error TS2322: Type 'string' is not assignable to type 'number'.",
        "CI pipeline execution 1-1 cancelled. Reason: One or more workflows were cancelled.",
    )
    d = decide(_job("Run npm run build"), parse_job_log(log))
    assert (d.claimed, d.rule_name, d.sub_label) == (True, "build_step_tool_error", "tsc")


def test_a_command_timeout_inside_a_build_does_not_count_as_a_step_timeout() -> None:
    log = _step_log("npm run build", "Command timed out after 300s: codegen")
    d = decide(_job("Run npm run build"), parse_job_log(log))
    assert (d.claimed, d.rule_name) == (True, "build_step_no_signature")


@pytest.mark.parametrize(
    ("step", "command", "output"),
    [
        ("Run npm run build", "npm run build", "Error: codegen failed"),  # no signature
        ("Run ./ci.sh", "./ci.sh", "src/a.ts(1,2): error TS2322: Bad type."),  # other step
        ("Run ./ci.sh", "./ci.sh", "src/a.ts(1,2): error TS2322: Bad.\nTests: 2 failed"),
        ("Run npm run build", "npm run build", "src/a.ts(1,2): error TS2322: Bad.\nERR_PNPM_X"),
    ],
)
def test_cut_short_logs_are_claimed_only_for_a_tool_error_in_a_build_step(
    step: str, command: str, output: str
) -> None:
    log = _step_log(command, *output.split("\n"), exit_line=False)
    d = decide(_job(step), parse_job_log(log))
    assert (d.claimed, d.rule_name) == (False, "not_build_unclear_cut_log")


@pytest.mark.parametrize(
    ("table", "claimed"),
    [
        (_nx_table(2, "web:e2e-ci--src/a.test.ts", "api:test"), False),
        (_nx_table(1, "web:oxlint"), True),
        (_nx_table(2, "web:build-base", "web:test"), True),
        (_nx_table(2, "web:test"), True),  # rows do not match the total: the table is ignored
        (_nx_table(1, "web:valid…"), True),  # neither a test nor a build target: as before
    ],
)
def test_failed_nx_tasks_decide_between_test_and_build(table: list[str], claimed: bool) -> None:
    d = decide(_job("Run Lint/Test/Build"), parse_job_log(_step_log("npm run ci", *table)))
    assert d.claimed is claimed
    assert d.rule_name == ("build_step_no_signature" if claimed else "not_build_test_failure")


def test_a_failed_nx_build_task_outweighs_test_output_in_the_same_step() -> None:
    log = _step_log("npm run ci", " FAIL  src/a.test.ts", *_nx_table(1, "web:typecheck"))
    d = decide(_job("Run Lint/Test/Build"), parse_job_log(log))
    assert (d.claimed, d.rule_name) == (True, "build_step_no_signature")
