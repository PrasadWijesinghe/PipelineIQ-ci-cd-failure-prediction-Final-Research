"""Command line: `python -m testing_expert.graph survey --repo owner/name --commits N`."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from .repo_source import GitError, open_github
from .settings import get_settings
from .survey import format_report, survey_repo


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command; returns the exit code."""
    parser = argparse.ArgumentParser(prog="python -m testing_expert.graph")
    commands = parser.add_subparsers(dest="command", required=True)
    survey = commands.add_parser("survey", help="measure the import map over recent commits")
    survey.add_argument("--repo", required=True, help="owner/name from config/repos/test.yaml")
    survey.add_argument("--commits", type=int, help="how many commits (default: from config)")
    survey.add_argument("--json", type=Path, help="also write the full report to this file")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    settings = get_settings()
    commits = settings.survey_commits if args.commits is None else args.commits
    if commits < 1:
        parser.error("--commits must be at least 1")
    try:
        started = time.perf_counter()
        source = open_github(args.repo, settings)
        cloned = time.perf_counter() - started
        report = survey_repo(source, args.repo, commits, settings)
    except (GitError, OSError, ValueError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1
    report["clone_seconds"] = round(cloned, 2)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    sys.stdout.write(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
