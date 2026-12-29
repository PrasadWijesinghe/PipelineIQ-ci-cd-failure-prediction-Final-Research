"""Past file-level results of the tests the change reaches (`igh_*`).

Only file-level results are read (`TestHistory.per_file`): which passing test-level rows are
stored was decided using later failures (`extract.prune_passing`), so they would leak the future.
A result counts only if its attempt completed strictly before `cutoff`.

Only reached tests within `history_steps` import steps count (config/test_features.yaml): at full
depth the reach covers so much of a repository that the numbers would be its average.

# DEFAULT: the history is that of the same job series, as for `ht_*`: a job says nothing about
# files it never runs. All past results count (no time window).

No file-level history at all (always so for Mocha, which prints no file names) means missing
values, not zeros. So does a change that reaches no test that close.

A close test whose only candidate results are ambiguous (a printed path that fits several files)
is "cannot tell", not "no history": it is left out of every value, numerator and denominator. When
no close test remains, every value is missing.
"""

from __future__ import annotations

from bisect import bisect_left
from math import fsum

from ._types import FeatureDict
from .connected import ConnectedTests
from .history import DAY
from .history_tests import TestHistory
from .settings import FeatureSettings

FEATURE_NAMES = (
    "igh_max_fail_rate",
    "igh_mean_fail_rate",
    "igh_history_share",
    "igh_days_since_failure",
)


def history_features(
    connected: ConnectedTests | None,
    history: TestHistory,
    cutoff: float,
    settings: FeatureSettings,
) -> FeatureDict:
    """Failure rates and last failure of the close reached tests, from results before `cutoff`."""
    out: FeatureDict = dict.fromkeys(FEATURE_NAMES)
    if connected is None or not any(ev[0][0] < cutoff for ev in history.per_file.values()):
        return out
    reached = [p for p, d in connected.reached_tests.items() if d <= settings.history_steps]
    if not reached:
        return out
    rates: list[float] = []
    judged = 0  # close tests whose history, or lack of it, is known
    last_failure: float | None = None
    for path in reached:
        events = sorted(
            event
            for result in connected.result_paths_of(path, history.per_file)
            for event in history.per_file[result]
        )
        prior = events[: bisect_left(events, (cutoff, -1))]
        # DEFAULT: a test with results of its own is judged on those alone, even if ambiguous ones
        # exist too: they cannot be given to one file.
        if not prior:
            judged += not any(
                history.per_file[result][0][0] < cutoff
                for result in connected.ambiguous_result_paths_of(path, history.per_file)
            )
            continue
        judged += 1
        rates.append(sum(failed for _, failed in prior) / len(prior))
        failures = [ts for ts, failed in prior if failed]
        if failures and (last_failure is None or failures[-1] > last_failure):
            last_failure = failures[-1]
    if not judged:
        return out
    # DEFAULT: 0.0 (not missing) when the job has file history, but none for these tests: that is a
    # measured share. The rates and the days stay missing.
    out["igh_history_share"] = len(rates) / judged
    if rates:
        out["igh_max_fail_rate"] = max(rates)
        out["igh_mean_fail_rate"] = fsum(rates) / len(rates)
    if last_failure is not None:
        out["igh_days_since_failure"] = (cutoff - last_failure) / DAY
    return out


def ambiguous_result_paths(connected: ConnectedTests, history: TestHistory, cutoff: float) -> int:
    """How many result paths seen before `cutoff` fit more than one file, so were not matched."""
    return sum(
        1
        for path, events in history.per_file.items()
        if events[0][0] < cutoff and len(connected.candidates(path)) > 1
    )
