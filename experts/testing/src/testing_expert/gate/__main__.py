"""Command line: `uv run --env-file .env python -m testing_expert.gate`."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

from ..graph.settings import get_settings
from ..model.data import repo_root
from .analyse import analyse
from .collect import collect
from .report import render
from .settings import load_gate_settings


def _plain(value: Any) -> Any:
    """JSON-ready copy; NaN becomes null."""
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return None if isinstance(value, float) and value != value else value


def main(argv: Sequence[str] | None = None) -> int:
    """Run the check and write its two reports; returns the exit code (0 whatever the verdict)."""
    parser = argparse.ArgumentParser(prog="python -m testing_expert.gate", description=__doc__)
    parser.add_argument(
        "--out",
        type=Path,
        default=repo_root() / "experts/testing/reports/connected_tests_gate",
        help="path of the reports without an extension (.json and .md are added)",
    )
    parser.add_argument("--force", action="store_true", help="overwrite earlier reports")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    files = [args.out.with_name(args.out.name + ending) for ending in (".json", ".md")]
    if not args.force and any(f.exists() for f in files):
        sys.stderr.write(f"refusing: {files[0]} or its .md exists (use --force)\n")
        return 1
    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.stderr.write("error: DATABASE_URL is not set\n")
        return 1
    settings = load_gate_settings()
    try:
        with psycopg.connect(url.replace("+psycopg", "")) as conn:
            data = collect(conn, repo_root(), settings, get_settings())
    except (OSError, ValueError, psycopg.Error) as exc:
        sys.stderr.write(f"error: {type(exc).__name__}: {str(exc)[:500]}\n")
        return 1
    result = {
        "written_at": datetime.now(UTC).isoformat(),
        "settings": asdict(settings),
        "data": data.info,
        **analyse(data.sample, data.commits.population, data.boundary, settings),
    }
    files[0].parent.mkdir(parents=True, exist_ok=True)
    files[0].write_text(json.dumps(_plain(result), indent=2) + "\n", encoding="utf-8")
    text = render(result)
    files[1].write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
