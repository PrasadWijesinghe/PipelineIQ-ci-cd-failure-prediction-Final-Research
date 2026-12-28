"""Router on real tool output: the Build expert's log fixtures (experts/build/tests/fixtures/logs).

Each build failure must go to the Build expert first; the dependency and test failures in the
same fixture set must not.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from api.router import decide, load_rules

from shared.contracts import Expert

LOGS = Path(__file__).resolve().parents[3] / "experts" / "build" / "tests" / "fixtures" / "logs"
RULES = load_rules()


@pytest.mark.parametrize(
    ("fixture", "step", "expert"),
    [
        ("tsc_typecheck_fail.log", "Run pnpm run typecheck", Expert.BUILD),
        ("tsc_pretty_build_fail.log", "Run npm run build", Expert.BUILD),
        ("eslint_fail.log", "Run pnpm run lint", Expert.BUILD),
        ("eslint_max_warnings.log", "Run npm run lint:ci", Expert.BUILD),
        ("prettier_fail.log", "Check formatting", Expert.BUILD),
        ("vite_build_fail.log", "Run npm run build", Expert.BUILD),
        ("webpack_build_fail.log", "Bundle", Expert.BUILD),
        ("esbuild_fail.log", "Run npx esbuild src/main.js --bundle", Expert.BUILD),
        ("dependency_eresolve.log", "Run npm install", Expert.DEPENDENCY),
        ("vitest_test_fail.log", "Run pnpm exec vitest run", Expert.TEST),
    ],
)
def test_real_failure_logs_route_to_the_right_expert(
    fixture: str, step: str, expert: Expert
) -> None:
    decision = decide(RULES, [step], (LOGS / fixture).read_text(encoding="utf-8"))
    assert decision.experts and decision.experts[0] is expert


def test_build_log_signals_alone_beat_a_neutral_step_name() -> None:
    # With an uninformative step name the log patterns must still pick Build.
    for fixture in ("prettier_fail.log", "esbuild_fail.log", "eslint_max_warnings.log"):
        decision = decide(RULES, ["Run ./ci.sh"], (LOGS / fixture).read_text(encoding="utf-8"))
        assert decision.experts[:1] == [Expert.BUILD], fixture


def test_oxfmt_failure_goes_to_build_despite_a_lockfile_install() -> None:
    # The install step's "--frozen-lockfile" scores for Dependency; the failed step must win.
    log = "##[group]Run pnpm install --frozen-lockfile\nFormat issues found in above 1 files."
    decision = decide(RULES, ["Check formatting"], log)
    assert decision.experts == [Expert.BUILD]


def test_coloured_esbuild_error_reaches_build() -> None:
    error = (
        '\x1b[31m✘ \x1b[41;31m[\x1b[41;97mERROR\x1b[41;31m]\x1b[0m \x1b[1mCould not resolve "./x"'
    )
    assert decide(RULES, ["Run ./ci.sh"], error).experts == [Expert.BUILD]
    # In a test step both experts look at it.
    assert set(decide(RULES, ["Test cf exports"], error).experts) == {Expert.BUILD, Expert.TEST}
