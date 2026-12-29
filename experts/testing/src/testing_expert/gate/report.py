"""Writes the check's result as a plain-language Markdown report."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .analyse import BAND_NAMES, CANDIDATES, GO, INCONCLUSIVE, NO_GO, RIVALS, TOO_LITTLE

_NAMES = {
    "v4": "v4 score alone",
    "v4_px": "v4 + px_ (same folder or package)",
    "v4_ig": "v4 + ig_ (reach over the import map)",
    "v4_igh": "v4 + igh_ (past results of the reached tests)",
    "v4_ig_igh": "v4 + ig_ + igh_",
}
_GROUP_TITLES = {
    "kind": "Genuine and flaky failures",
    "rule_name": "By label rule",
    "label_confidence": "By label confidence",
    "failing_test_changed": "Did the commit change the failing test file itself?",
}


def _n(value: float | None, digits: int = 3) -> str:
    return "n/a" if value is None or value != value else f"{value:.{digits}f}"


def _gain(g: Mapping[str, float]) -> str:
    return f"{g['gain']:+.3f} ({g['low']:+.3f} to {g['high']:+.3f})"


def _table(head: Sequence[str], rows: Sequence[Sequence[object]]) -> str:
    # A cell can hold a repository or event name; keep it on one line and in its column.
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for row in rows:
        cells = [str(c).replace("|", "\\|").replace("\n", " ") for c in row]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _pairs(numbers: Mapping[str, Any], model: str) -> str:
    """The ROC-AUC gains of one model in everyday words."""
    base = 100 * numbers["models"]["v4"]["roc_auc"]
    said = []
    for rival, name in zip(RIVALS, ("the v4 score alone", "v4 + px_"), strict=True):
        g = numbers["gains"][model][rival]["roc_auc"]
        low, middle, high = (100 * g[k] for k in ("low", "gain", "high"))
        said.append(f"{middle:+.1f} pairs against {name} (likely {low:+.1f} to {high:+.1f})")
    return (
        f"Of 100 pairs of one failing and one similar passing commit, the v4 score puts "
        f"{base:.0f} in the right order (50 is guessing). These features change that by "
        f"{' and by '.join(said)}."
    )


def _detectable(found: Mapping[str, Any] | None, power: float) -> str:
    if found is None:
        return "Even the largest planted gain was not found often enough, so this sample is weak."
    return (
        f"To get a GO {power:.0%} of the time with these commits, the real gain over v4 has to be "
        f"about {'at most ' if found['or_less'] else ''}{100 * found['roc_auc']:.1f} pairs of 100 "
        f"(ROC-AUC +{found['roc_auc']:.3f}, PR-AUC about {found['pr_auc']:+.3f})."
    )


def _changes(verdicts: Mapping[str, Any], name: str, verdict: str) -> list[str]:
    return [
        f"{key} ({entry['verdicts'][name]})"
        for key, entry in verdicts.items()
        if entry["verdicts"][name] != verdict
    ]


def _verdict_text(result: Mapping[str, Any], settings: Mapping[str, Any]) -> str:
    lines = []
    numbers = result["numbers"]
    useful = 100 * settings["min_useful_roc_gain"]
    for name, entry in result["verdicts"].items():
        verdict = entry["verdict"]
        said = [f"- **{name}: {verdict}.**"]
        if verdict == TOO_LITTLE:
            said.append(
                f"{numbers['failing_commits'] if numbers else 0} failing commits could be scored; "
                f"the rule needs {settings['min_failing']}."
            )
        else:
            meaning = {
                GO: "The gain is real against both rivals.",
                NO_GO: f"A useful gain ({useful:g} more of 100 pairs) is ruled out against at "
                "least one rival, for models trained on this many commits.",
                INCONCLUSIVE: "The sample neither shows a gain nor rules out a useful one "
                f"({useful:g} more of 100 pairs). More failing commits are needed.",
            }
            said += [
                meaning[verdict],
                _pairs(numbers, CANDIDATES[name]),
                _detectable(entry["smallest_detectable"], settings["power"]),
            ]
        warnings = []
        if (other := result["same_branch_together"][name]) != verdict:
            warnings.append(
                f"it becomes {other} when failing commits of one branch are drawn together"
            )
        if repos := _changes(result["without_repo"], name, verdict):
            warnings.append(f"it changes without {', '.join(repos)}")
        if (other := result["without_streaks"]["verdicts"][name]) != verdict:
            warnings.append(f"it becomes {other} without commits that follow a failure streak")
        if warnings:
            said.append(f"**Not robust:** {'; '.join(warnings)}.")
        lines.append(" ".join(said))
    return "\n".join(lines)


def _breakdown(entries: Mapping[str, Mapping[str, Any]], first: str, with_rate: bool) -> str:
    rows = []
    for name, e in entries.items():
        row: list[object] = [name, e["failing_commits"]]
        if with_rate:
            row.append(_n(e["failure_rate"]))
        if "gains" in e:
            row.append(_n(e["models"]["v4"]["pr_auc"]))
            row += [_gain(e["gains"][m]["v4"]["pr_auc"]) for m in ("v4_px", "v4_ig", "v4_ig_igh")]
            row.append(_gain(e["gains"]["v4_ig"]["v4_px"]["pr_auc"]))
        else:
            row += ["too few", "", "", "", ""]
        rows.append(row)
    head = [first, "failing commits"]
    if with_rate:
        head.append("true failure rate")
    head += ["PR-AUC v4", "+ px_", "+ ig_", "+ ig_ + igh_", "ig_ over px_"]
    return _table(head, rows) if rows else "No data."


def render(result: Mapping[str, Any]) -> str:
    """The Markdown report of one run."""
    settings, info, numbers = result["settings"], result["data"], result["numbers"]
    parts = [
        "# Connected tests: go or no-go",
        "Do the import-map features (`ig_`, `igh_`) rank failing commits above similar passing "
        "commits better than the v4 score, and better than the simple same-folder rival (`px_`)? "
        f"Training period only (it ends {info['training_period_ends']}). The rule was fixed in "
        "`config/test_graph.yaml` before the run.",
        "## Verdict",
        _verdict_text(result, settings),
        f"**The rule.** GO: against both rivals, the whole {settings['confidence']:.0%} interval "
        "of the ROC-AUC gain is above zero, and the PR-AUC gain is positive. NO-GO: against one "
        f"rival, that interval ends below +{settings['min_useful_roc_gain']:g}. INCONCLUSIVE: "
        "neither. "
        "ROC-AUC decides because PR-AUC is too noisy on this few failures; whether a new model "
        "ships is still judged on PR-AUC. Each of the two feature sets gets its own verdict.",
        "## How to read the numbers",
        "- **A commit counts once.** Its matrix jobs, runs and re-runs are collapsed. It is "
        "failing when any labelled test job of it failed.\n"
        "- **Compared only inside a repo.** Every failing commit is compared with passing commits "
        "of the same repo, job and event type, close in time and in number of changed files. "
        "Results are averaged over repos by their number of failing commits.\n"
        "- **PR-AUC** says how clean the top of the ranking is. It is weighted back to each repo's "
        "true share of failing commits, so it is not the inflated value of a matched sample. The "
        "passing commits are similar ones, not all, so do not compare it with PR-AUC in the model "
        "reports. **ROC-AUC** is the chance that a failing commit ranks above a passing one.\n"
        "- **The failure rate covers labelled failures only.** Failed test jobs that no rule could "
        "label are not counted, so the real share of failing commits is higher.\n"
        "- **Out of fold.** Every score comes from models trained on older commits only.\n"
        "- Numbers in brackets are intervals from drawing whole commits again, within each repo.",
    ]
    if numbers:
        rows = []
        for model, name in _NAMES.items():
            gains = numbers["gains"].get(model, {})
            rows.append(
                [
                    name,
                    _n(numbers["models"][model]["pr_auc"]),
                    *(_gain(gains[r]["pr_auc"]) if r in gains else "" for r in RIVALS),
                    _n(numbers["models"][model]["roc_auc"]),
                    *(_gain(gains[r]["roc_auc"]) if r in gains else "" for r in RIVALS),
                ]
            )
        head = ["model", "PR-AUC", "gain over v4", "gain over v4 + px_"]
        head += ["ROC-AUC", "gain over v4", "gain over v4 + px_"]
        parts += [
            "## Results",
            f"{numbers['failing_commits']} failing and {numbers['passing_commits']} passing "
            f"commits scored in {len(numbers['repos'])} repos. All models except the first also "
            "know the number of changed files, so size alone cannot make a feature win.",
            _table(head, rows),
        ]
    parts += ["## Per repo", _breakdown(result["per_repo"], "repo", with_rate=True)]
    left_out = {
        **result["without_repo"],
        "commits after a failure streak": result["without_streaks"],
    }
    rows = [
        [name, e["failing_commits"], *(e["verdicts"][c] for c in CANDIDATES)]
        for name, e in left_out.items()
    ]
    parts += [
        "## Verdict with a part left out",
        "One repo at a time, then all commits whose job had already failed several times in a row. "
        "The label rule `persistent_failure_streak` calls a commit failing because of such a "
        "streak, and `igh_` is built from past failures too, so a win there could be circular. "
        "Passing commits after a streak are left out as well, to keep the two sides alike.",
        _table(["left out", "failing commits", *CANDIDATES], rows),
    ]
    for column, title in _GROUP_TITLES.items():
        parts += [f"## {title}", _breakdown(result["groups"][column], "group", with_rate=False)]
    reach = result["reach"]
    parts += [
        "## Are the failing tests really connected?",
        "Not part of the verdict. Failing test files against the average unchanged test file of "
        f"the same commit, over {reach['commits']} failing commits with a known test file that the "
        "commit did not change itself.",
    ]
    if reach["commits"]:
        parts.append(
            _table(
                ["connected", "failing test files", "average test file", "difference"],
                [
                    [
                        band.replace("_", " "),
                        _n(b["failing_test_files"]),
                        _n(b["average_unchanged_test_file"]),
                        f"{b['difference']['mean']:+.3f} "
                        f"({b['difference']['low']:+.3f} to {b['difference']['high']:+.3f})",
                    ]
                    for band in BAND_NAMES
                    for b in [reach["bands"][band]]
                ],
            )
        )
    missed = info["commits_without_a_map"]
    parts += [
        "## From all commits to the sample",
        _table(
            ["step", "commits"],
            [
                ["failing commits with a label and a v4 score", info["failing_commits"]],
                ["passing commits with a v4 score", info["passing_commits"]],
                [
                    "passing commits left out: another test job failed without a usable label",
                    info["passing_commits_left_out_as_unclear"],
                ],
                ["failing commits not sampled (limit per repo)", info["failing_not_sampled"]],
                [
                    "failing commits left out: no similar passing commit",
                    info["failing_without_match"],
                ],
                ["commits sampled, both sides", info["sampled_commits"]],
                ["sampled commits without an import map", sum(missed.values())],
            ],
        ),
        "## Commits with an import map",
        f"{info['mapped_commits']} of {info['sampled_commits']} sampled commits. The others are "
        "left out on both sides. If failing and passing commits differ much here, be careful with "
        "the verdict.",
        _table(
            ["event", "outcome", "commits", "with a map", "share"],
            [
                [h["event"], h["outcome"], h["commits"], h["mapped"], f"{h['share']:.0%}"]
                for h in info["map_hit_rate"]
            ],
        ),
        "Reasons: " + (", ".join(f"{k} {v}" for k, v in missed.items()) or "none") + ".",
        "## Limits",
        "- Labels come from rules. Failed test jobs without a usable label are left out, and so "
        "are passing commits that had one.\n"
        "- The intervals do not include the uncertainty of fitting the models, and commits of one "
        "branch can be alike (see the warning at the verdict, if any).\n"
        "- A pull request commit is mapped from that commit's own change, while CI tests the whole "
        "pull request. A failure caused by an earlier commit of the same pull request looks "
        "unconnected here, which makes the features look weaker than they are.\n"
        "- A NO-GO is about models trained on this many commits. With many more, the same features "
        "could do better.",
    ]
    return "\n\n".join(parts) + "\n"
