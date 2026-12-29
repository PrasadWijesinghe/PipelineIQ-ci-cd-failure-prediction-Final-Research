"""Reads commits of a repository through a bare, blobless clone.

The repository is untrusted. Git is always called with a list of arguments (no shell), there is no
working tree, no hooks run, no credentials are offered and every call has a time limit.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .settings import GraphSettings, load_allowed_repos

_SHA = re.compile(r"[0-9a-f]{40}")
_FULL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
_CHUNK = 65536
_NOT_FILES = ("120000", "160000")  # symlink, submodule
_ABSENT = "000000"
_STATUS = {"A": "added", "M": "modified", "D": "removed", "R": "renamed", "T": "modified"}

# `-c` options are inherited by the git processes that git starts itself.
_OPTIONS = (
    "credential.helper=",
    f"core.hooksPath={os.devnull}",
    "core.fsmonitor=false",
    "gc.auto=0",
    "maintenance.auto=false",
)


class GitError(RuntimeError):
    """A git call failed or timed out, or a request was refused."""


@dataclass(frozen=True)
class TreeEntry:
    """One regular file of a commit."""

    path: str
    oid: str


@dataclass(frozen=True)
class DiffEntry:
    """One changed file between two commits; `oid` is None for a removed file."""

    path: str
    status: str
    previous_path: str | None
    oid: str | None


def check_sha(sha: str) -> str:
    """Return `sha` when it is a full 40-character commit id; raise otherwise."""
    if not _SHA.fullmatch(sha):
        raise GitError(f"not a 40-character commit id: {sha[:60]!r}")
    return sha


def _environment(protocol: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "SSH_"))}
    # DEFAULT: the user's git config and ~/.netrc are hidden, so no credential can be used.
    env.update(
        HOME=os.devnull,
        XDG_CONFIG_HOME=os.devnull,
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL=protocol,
        LC_ALL="C",
    )
    return env


def _kill(process: subprocess.Popen[bytes]) -> None:
    """Stop git and the helper processes it started."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        if hasattr(os, "killpg"):
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()


def _run(
    args: list[str],
    *,
    protocol: str,
    timeout: float,
    stdin: bytes | None = None,
    lazy_fetch: bool = False,
) -> bytes:
    command = ["git"]
    for option in _OPTIONS:
        command += ["-c", option]
    env = _environment(protocol)
    if not lazy_fetch:
        # Missing blobs are fetched in bulk (see `prefetch`), never one by one.
        env["GIT_NO_LAZY_FETCH"] = "1"
    process = subprocess.Popen(
        command + args,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    try:
        out, err = process.communicate(stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill(process)
        process.communicate()
        raise GitError(f"git {args[-1][:60]!r} took more than {timeout:g} s") from None
    except BaseException:
        _kill(process)
        raise
    if process.returncode != 0:
        lines = err.decode("utf-8", "replace").strip().splitlines()
        raise GitError(f"git failed ({process.returncode}): {lines[-1][:300] if lines else ''}")
    return out


class RepoSource:
    """A local bare repository (normally a blobless clone)."""

    def __init__(self, git_dir: Path, settings: GraphSettings, protocol: str = "https") -> None:
        self.git_dir = Path(git_dir)
        self.settings = settings
        self.protocol = protocol
        self._present: set[str] = set()  # blobs already known to be in the clone

    def _git(
        self,
        *args: str,
        stdin: bytes | None = None,
        timeout: float | None = None,
        lazy_fetch: bool = False,
    ) -> bytes:
        return _run(
            [f"--git-dir={self.git_dir}", *args],
            protocol=self.protocol,
            timeout=timeout or self.settings.git_seconds,
            stdin=stdin,
            lazy_fetch=lazy_fetch,
        )

    def head(self) -> str:
        """Commit id of the default branch."""
        return check_sha(self._git("rev-parse", "--verify", "HEAD^{commit}").decode().strip())

    def update(self) -> None:
        """Bring the branches up to date with the remote."""
        self._git(
            "fetch", "--no-tags", "--prune", "--recurse-submodules=no", "--filter=blob:none",
            "origin", "+refs/heads/*:refs/heads/*",
            timeout=self.settings.fetch_seconds,
        )  # fmt: skip

    def tree(self, sha: str) -> list[TreeEntry]:
        """Every regular file of a commit; symlinks and submodules are left out."""
        out = self._git("ls-tree", "-r", "-z", "--full-tree", check_sha(sha), "--")
        entries: list[TreeEntry] = []
        for record in out.split(b"\0"):
            if not record:
                continue
            meta, _, name = record.partition(b"\t")
            mode, kind, oid = meta.decode("ascii").split(" ")
            if kind != "blob" or mode in _NOT_FILES:
                continue
            entries.append(TreeEntry(name.decode("utf-8", "replace"), oid))
            if len(entries) > self.settings.max_files:
                raise GitError(f"commit has more than {self.settings.max_files} files")
        return entries

    def missing_blobs(self, sha: str) -> set[str]:
        """Objects of a commit that are not in the local clone."""
        out = self._git(
            "rev-list", "--objects", "--no-walk", "--missing=print", check_sha(sha), "--"
        )
        return {line[1:].decode("ascii") for line in out.splitlines() if line.startswith(b"?")}

    def _fetch(self, oids: list[str]) -> None:
        """Fetch many blobs in one request, the way git fills a partial clone itself."""
        self._git(
            "-c", "fetch.negotiationAlgorithm=noop", "fetch", "origin", "--no-tags",
            "--no-write-fetch-head", "--recurse-submodules=no", "--filter=blob:none", "--stdin",
            stdin="".join(f"{oid}\n" for oid in oids).encode("ascii"),
            timeout=self.settings.fetch_seconds,
        )  # fmt: skip

    def prefetch(self, sha: str, oids: Iterable[str]) -> None:
        """Make sure these files of commit `sha` are local, with at most one fetch."""
        unknown = {check_sha(oid) for oid in oids} - self._present
        if not unknown:
            return
        absent = sorted(self.missing_blobs(sha) & unknown)
        if absent:
            self._fetch(absent)
        self._present |= unknown

    def read_blobs(self, sha: str, oids: Iterable[str], max_bytes: int) -> dict[str, bytes | None]:
        """Contents of files of commit `sha`; None for a file larger than `max_bytes`."""
        wanted = sorted(set(oids))
        if not wanted:
            return {}
        self.prefetch(sha, wanted)
        return self._cat_file(wanted, max_bytes)

    def _cat_file(self, oids: list[str], max_bytes: int) -> dict[str, bytes | None]:
        command = ["git"]
        for option in _OPTIONS:
            command += ["-c", option]
        command += [f"--git-dir={self.git_dir}", "cat-file", "--batch"]
        env = _environment(self.protocol)
        env["GIT_NO_LAZY_FETCH"] = "1"
        found: dict[str, bytes | None] = {}
        with tempfile.TemporaryFile() as requests:
            requests.write("".join(f"{oid}\n" for oid in oids).encode("ascii"))
            requests.seek(0)
            process = subprocess.Popen(
                command,
                stdin=requests,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
            timer = threading.Timer(self.settings.git_seconds, _kill, [process])
            timer.start()
            try:
                assert process.stdout is not None
                for oid in oids:
                    header = process.stdout.readline().split()
                    if len(header) != 3 or header[1] != b"blob":
                        raise GitError(f"cannot read blob {oid}")
                    size = int(header[2])
                    if size <= max_bytes:
                        data = process.stdout.read(size)
                        if len(data) != size:
                            raise GitError(f"cannot read blob {oid}")
                        found[oid] = data
                    else:
                        left = size
                        while left and (chunk := process.stdout.read(min(left, _CHUNK))):
                            left -= len(chunk)
                        found[oid] = None
                    process.stdout.read(1)
            finally:
                timer.cancel()
                _kill(process)
                process.communicate()
        return found

    def commits(self, limit: int) -> list[tuple[str, str | None]]:
        """Newest non-merge commits of the default branch as (commit, first parent)."""
        out = self._git(
            "rev-list", "--no-merges", "--parents", f"--max-count={int(limit)}", self.head(), "--"
        )
        rows = (line.split() for line in out.decode("ascii").splitlines())
        return [(r[0], r[1] if len(r) > 1 else None) for r in rows if r]

    def diff(self, base: str, head: str) -> list[DiffEntry]:
        """Files changed from `base` to `head`. Only exact renames are reported as renames."""
        out = self._git(
            "diff-tree", "-r", "-z", "--raw", "--no-abbrev", "-M100%",
            check_sha(base), check_sha(head), "--",
        )  # fmt: skip
        fields = [f.decode("utf-8", "replace") for f in out.split(b"\0")]
        changes: list[DiffEntry] = []
        index = 0
        while index < len(fields) and fields[index].startswith(":"):
            old_mode, new_mode, _, oid, letter = fields[index][1:].split(" ")
            path, previous = fields[index + 1], None
            index += 2
            if letter.startswith(("R", "C")):
                previous, path = path, fields[index]
                index += 1
            status = _STATUS.get(letter[0], "modified")
            if new_mode in _NOT_FILES:
                if old_mode in (*_NOT_FILES, _ABSENT):
                    continue
                status = "removed"  # a file turned into a symlink or submodule
            if status == "removed":
                if old_mode in _NOT_FILES:
                    continue
                changes.append(DiffEntry(path, status, previous, None))
            else:
                changes.append(DiffEntry(path, status, previous, oid))
        return changes


def clone(url: str, destination: Path, settings: GraphSettings, protocol: str) -> RepoSource:
    """Bare, blobless clone of `url`. Use `open_github` for real repositories."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = Path(tempfile.mkdtemp(prefix=".clone-", dir=destination.parent))
    try:
        _run(
            ["clone", "--bare", "--filter=blob:none", "--no-tags", "--", url, str(partial)],
            protocol=protocol,
            timeout=settings.clone_seconds,
        )
        os.replace(partial, destination)
    finally:
        shutil.rmtree(partial, ignore_errors=True)
    return RepoSource(destination, settings, protocol)


def allowed_name(full_name: str, allowed: dict[str, str] | None = None) -> str:
    """The listed spelling of `owner/name`; raises for a repo that is not on our list."""
    allowed = load_allowed_repos() if allowed is None else allowed
    name = allowed.get(full_name.lower(), "")
    if not _FULL_NAME.fullmatch(full_name) or not _FULL_NAME.fullmatch(name):
        raise GitError(f"{full_name[:150]!r} is not listed in config/repos/test.yaml")
    if name.split("/")[1] in (".", ".."):
        raise GitError(f"{full_name[:150]!r} is not a repository name")
    return name


def open_github(
    full_name: str, settings: GraphSettings, cache_dir: Path | None = None
) -> RepoSource:
    """Clone (or update) a public GitHub repo that is listed in config/repos/test.yaml."""
    name = allowed_name(full_name)
    destination = (cache_dir or settings.cache_dir) / "repos" / f"{name.replace('/', '__')}.git"
    if destination.is_dir():
        source = RepoSource(destination, settings, "https")
        source.update()
        return source
    return clone(f"https://github.com/{name}.git", destination, settings, "https")
