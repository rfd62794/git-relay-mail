"""One git branch used as an append-only store, written with plumbing only.

Writes never touch the checkout's working tree, index or current branch: each commit is
built in a private temporary index (hash-object, update-index, write-tree, commit-tree)
and pushed straight to ``refs/heads/<branch>`` on the remote. A push that loses a race is
retried from a fresh fetch, so concurrent writers from different clones never lose data.
"""

from __future__ import annotations

import os
import random
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

COMMITTER = {
    "GIT_AUTHOR_NAME": "git-relay-mail",
    "GIT_AUTHOR_EMAIL": "relay-mail@localhost.invalid",
    "GIT_COMMITTER_NAME": "git-relay-mail",
    "GIT_COMMITTER_EMAIL": "relay-mail@localhost.invalid",
}
# Push errors that mean "someone else pushed first": fetch and try again.
_RACE_MARKERS = ("rejected", "non-fast-forward", "fetch first", "cannot lock ref",
                 "failed to update ref", "but expected", "stale info")


class GitError(RuntimeError):
    pass


class GitBranch:
    def __init__(self, repo: str | Path = ".", branch: str = "relay-mail",
                 remote: str = "origin", *, retries: int = 8, base_delay: float = 0.1):
        self.repo = Path(repo)
        self.branch = branch
        self.remote = remote
        self.retries = retries
        self.base_delay = base_delay

    @property
    def tracking_ref(self) -> str:
        return f"refs/remotes/{self.remote}/{self.branch}"

    # ---- low level -------------------------------------------------------------------------

    def git(self, *args: str, input_text: str | None = None,
            env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        # Never prompt for credentials: a background read must fail fast, not hang.
        full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
        # errors="replace": a file with invalid UTF-8 (anyone can push one) must not stop
        # every reader. A replaced character simply makes that line fail its signature.
        return subprocess.run(
            ["git", *args], cwd=self.repo, input=input_text, capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=full_env, timeout=120,
            stdin=None if input_text is not None else subprocess.DEVNULL)

    def _ok(self, *args: str, input_text: str | None = None,
            env: dict[str, str] | None = None) -> str:
        r = self.git(*args, input_text=input_text, env=env)
        if r.returncode != 0:
            raise GitError(f"git {args[0]} failed: {r.stderr.strip()[:300]}")
        return r.stdout

    def common_dir(self) -> Path:
        """The repository's shared .git directory (for local, never-committed state)."""
        out = self._ok("rev-parse", "--git-common-dir").strip()
        path = Path(out)
        return path if path.is_absolute() else (self.repo / path).resolve()

    # ---- reading ---------------------------------------------------------------------------

    def fetch(self) -> str | None:
        """Fetch the branch; its tip sha, or None when the remote has no such branch."""
        r = self.git("fetch", "-q", self.remote, f"+refs/heads/{self.branch}:{self.tracking_ref}")
        if r.returncode != 0:
            err = r.stderr.lower()
            if "couldn't find remote ref" in err or "no such ref" in err:
                return None
            raise GitError(f"git fetch failed: {r.stderr.strip()[:300]}")
        r = self.git("rev-parse", "--verify", "-q", self.tracking_ref)
        if r.returncode != 0:
            return None
        return r.stdout.strip() or None

    def read(self, tip: str | None, path: str, ref: str | None = None) -> str:
        """A file's content at `tip` (or at `ref`), "" when absent."""
        where = ref or tip
        if where is None:
            return ""
        r = self.git("show", f"{where}:{path}")
        return r.stdout if r.returncode == 0 else ""

    def files(self, tip: str | None, prefix: str, ref: str | None = None) -> list[str]:
        """File paths under `prefix/` at `tip` (or at `ref`)."""
        where = ref or tip
        if where is None:
            return []
        r = self.git("ls-tree", "-r", "-z", "--name-only", where, "--", prefix.rstrip("/") + "/")
        return sorted(p for p in r.stdout.split("\0") if p) if r.returncode == 0 else []

    # ---- writing ---------------------------------------------------------------------------

    def _commit(self, tip: str | None, contents: dict[str, str], message: str) -> str:
        fd, index = tempfile.mkstemp(prefix="relay-mail-", suffix=".index")
        os.close(fd)
        os.unlink(index)  # git creates the index file itself
        env = {"GIT_INDEX_FILE": index, **COMMITTER}
        try:
            if tip:
                self._ok("read-tree", tip, env=env)
            for path, content in contents.items():
                blob = self._ok("hash-object", "-w", "--stdin", input_text=content).strip()
                self._ok("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}",
                         env=env)
            tree = self._ok("write-tree", env=env).strip()
            parents = ["-p", tip] if tip else []
            return self._ok("commit-tree", tree, *parents, "-m", message, env=env).strip()
        finally:
            if os.path.exists(index):
                os.unlink(index)

    def update(self, change: Callable[[str | None], dict[str, str] | None],
               message: str) -> str | None:
        """Commit `change(tip)` on top of the current remote tip and push it.

        `change` gets the freshly fetched tip and returns {path: full new content}, or
        None when there is nothing to write (for example, the record is already there).
        On a lost push race the branch is fetched again and `change` re-applied, with
        jittered exponential backoff. Returns the new tip, or None when nothing changed.
        """
        last = ""
        for attempt in range(self.retries):
            tip = self.fetch()
            contents = change(tip)
            if not contents:
                return None
            sha = self._commit(tip, contents, message)
            r = self.git("push", "-q", self.remote, f"{sha}:refs/heads/{self.branch}")
            if r.returncode == 0:
                self.git("update-ref", self.tracking_ref, sha)
                return sha
            last = r.stderr.strip()
            if not any(m in last.lower() for m in _RACE_MARKERS):
                raise GitError(f"git push failed: {last[:300]}")
            delay = self.base_delay * (2 ** min(attempt, 5))
            time.sleep(delay * (0.5 + random.random()))
        raise GitError(f"could not push {self.branch} after {self.retries} tries: {last[:300]}")
