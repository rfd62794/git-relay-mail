"""The mailbox: the pure core wired to a git branch and a cursor file.

Branch layout::

    README.md                  what this branch is
    identity/<install>.pub     public key of an install (one line, see keys.py)
    identity/<install>.actors  actor names that install may speak for, one per line
    mail/<YYYY-MM-DD>.jsonl    signed records, one JSON object per line, append-only
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from . import core, cursorfile, keys
from .core import BROADCAST, IDENTITY_DIR, MAIL_DIR, Directory, MailError, Page, Verdict
from .gitstore import GitBranch

README = """# relay-mail branch

This branch carries signed messages for git-relay-mail. It is append-only and written
by tools, not by hand.

- `identity/<install>.pub`: an install's Ed25519 public key.
- `identity/<install>.actors`: the actor names that install may sign for.
- `mail/<YYYY-MM-DD>.jsonl`: one signed message per line.
"""


@dataclass
class ReadResult:
    page: Page
    cursor_state: str
    malformed: int = 0


@dataclass
class Check:
    """One record from `verify_all`, with its verdict and where it was found."""

    path: str
    record: dict
    verdict: Verdict
    duplicate: bool = False


@dataclass
class VerifyReport:
    checks: list[Check] = field(default_factory=list)
    malformed: dict[str, int] = field(default_factory=dict)

    @property
    def bad(self) -> list[Check]:
        return [c for c in self.checks if c.verdict.ok is False]


class Mailbox:
    def __init__(self, repo: str | Path = ".", *, branch: str = "relay-mail",
                 remote: str = "origin", identity_ref: str | None = None,
                 retries: int = 8, base_delay: float = 0.1):
        self.store = GitBranch(repo, branch, remote, retries=retries, base_delay=base_delay)
        # Identities are read from the mail branch itself unless another ref (for example
        # a protected main branch) is named. That ref is read locally; fetch it yourself.
        self.identity_ref = identity_ref

    # ---- setup -----------------------------------------------------------------------------

    def init(self) -> bool:
        """Create the mail branch on the remote. False when it already exists."""
        created = self.store.update(
            lambda tip: None if tip else {"README.md": README},
            "relay-mail: create mail branch")
        return created is not None

    def publish_identity(self, install: str, raw_pub: bytes, actors: list[str], *,
                         replace: bool = False) -> bool:
        """Commit `identity/<install>.pub` and `.actors` to the mail branch.
        Refuses to swap an existing different key unless `replace` is set, and refuses an
        actor that another install already declares (an actor belongs to one install)."""
        if self.identity_ref:
            raise MailError(f"identities are read from {self.identity_ref!r}, not the mail "
                            "branch; commit identity/ files there yourself")
        core.check_name(install, "install")
        for a in actors:
            core.check_name(a, "actor")
            if a == BROADCAST:
                raise MailError(f"{BROADCAST!r} is reserved")
        pub = keys.pub_line(raw_pub, install)
        body = "".join(f"{a}\n" for a in sorted(set(actors)))

        def change(tip: str | None) -> dict[str, str] | None:
            if tip is None:
                raise MailError("no mail branch yet; run init first")
            current = self.directory(tip)
            for a in actors:
                taken = [i for i in current.owners(a) if i != install]
                if taken:
                    raise MailError(f"actor {a!r} is already declared by install {taken[0]!r}; "
                                    "an actor belongs to one install, so remove it there first")
            old = self.store.read(tip, f"{IDENTITY_DIR}/{install}.pub")
            if old and old != pub and not replace:
                raise MailError(f"install {install!r} already has a different key published")
            old_actors = self.store.read(tip, f"{IDENTITY_DIR}/{install}.actors")
            if old == pub and old_actors == body:
                return None
            return {f"{IDENTITY_DIR}/{install}.pub": pub,
                    f"{IDENTITY_DIR}/{install}.actors": body}

        return self.store.update(change, f"relay-mail: publish identity {install}") is not None

    # ---- reading the branch ----------------------------------------------------------------

    def directory(self, tip: str | None) -> Directory:
        ref = self.identity_ref
        keys_: dict[str, bytes] = {}
        actors: dict[str, frozenset[str]] = {}
        for path in self.store.files(tip, IDENTITY_DIR, ref=ref):
            name = path.rsplit("/", 1)[-1]
            install, _, ext = name.rpartition(".")
            if not core.valid_name(install):
                continue
            text = self.store.read(tip, path, ref=ref)
            if ext == "pub":
                try:
                    raw, named = keys.parse_pub(text)
                except keys.KeyFileError:
                    continue
                if named == install:  # the file name and the line must agree
                    keys_[install] = raw
            elif ext == "actors":
                actors[install] = core.parse_actors(text)
        return Directory(keys_, actors)

    def raw_records(self, tip: str | None) -> tuple[list[tuple[str, dict]], dict[str, int]]:
        """Every well-formed record as (path, record), and per-file malformed line counts."""
        out: list[tuple[str, dict]] = []
        malformed: dict[str, int] = {}
        for path in self.store.files(tip, MAIL_DIR):
            if not path.endswith(".jsonl"):
                continue
            recs, bad = core.parse_lines(self.store.read(tip, path))
            out.extend((path, r) for r in recs)
            if bad:
                malformed[path] = bad
        return out, malformed

    # ---- operations ------------------------------------------------------------------------

    def send(self, *, install: str, sender: str, to: str, text: str,
             private_key=None, kind: str | None = None, topic: str | None = None) -> dict:
        """Sign (when a key is given) and append one message. Returns the stored record."""
        tip = self.store.fetch()
        if tip is None:
            raise MailError("no mail branch yet; run init first")
        directory = self.directory(tip)
        if to != BROADCAST and to not in directory.declared():
            raise MailError(f"no install declares {to!r}; add it to identity/<install>.actors")
        if private_key is not None:
            if not directory.declares(install, sender):
                raise MailError(f"install {install!r} does not declare actor {sender!r}")
            if len(directory.owners(sender)) > 1:
                raise MailError(f"actor {sender!r} is declared by more than one install "
                                f"({', '.join(directory.owners(sender))}); fix identity/ first")
        at = core.utc_now_iso()
        rec = core.make_record(mid=core.new_mid(install), at=at, sender=sender, to=to,
                               text=text, kind=kind, topic=topic)
        if private_key is not None:
            rec = core.sign_record(rec, private_key, install)
        path, line = core.mail_path(at), core.record_line(rec)

        def change(tip: str | None) -> dict[str, str] | None:
            body = self.store.read(tip, path)
            landed, _ = core.parse_lines(body)
            if any(r["mid"] == rec["mid"] for r in landed):  # an earlier attempt landed
                return None
            if body and not body.endswith("\n"):
                body += "\n"
            return {path: body + line}

        self.store.update(change, f"relay-mail: {rec['mid']} {sender} -> {to}")
        return rec

    def _view(self) -> tuple[list[dict], Directory, int]:
        tip = self.store.fetch()
        directory = self.directory(tip)
        pairs, malformed = self.raw_records(tip)
        return core.dedupe((r for _, r in pairs), directory), directory, sum(malformed.values())

    def read(self, reader: str, cursor_path: str | Path, *, strict: bool = False,
             limit: int = 50, move: bool = True) -> ReadResult:
        """The next page of new mail for `reader`. Moves the cursor past the page only
        (never past mail it did not return); `move=False` peeks."""
        core.check_name(reader, "reader")
        records, directory, malformed = self._view()
        cursor, state = cursorfile.load(cursor_path)
        page = core.select(records, reader=reader, cursor=cursor, directory=directory,
                           strict=strict, limit=limit)
        if move and page.consumed:
            cursorfile.save(cursor_path, cursor.advance(page.consumed, _now_ms()))
        return ReadResult(page, state, malformed)

    def ack(self, reader: str, cursor_path: str | Path, upto: str | None = None) -> int:
        """Mark new mail read without listing it: all of it, or only mids <= `upto`."""
        core.check_name(reader, "reader")
        records, _, _ = self._view()
        cursor, _ = cursorfile.load(cursor_path)
        mids = [r["mid"] for r in records
                if core.addressed_to(r, reader) and cursor.is_new(r["mid"])
                and (upto is None or r["mid"] <= upto)]
        if mids:
            cursorfile.save(cursor_path, cursor.advance(mids, _now_ms()))
        return len(mids)

    def verify_all(self) -> VerifyReport:
        """A verdict for every record on the branch, flagging repeated mids."""
        tip = self.store.fetch()
        directory = self.directory(tip)
        pairs, malformed = self.raw_records(tip)
        seen: set[str] = set()
        report = VerifyReport(malformed=malformed)
        for path, rec in pairs:
            report.checks.append(Check(path, rec, core.verdict(rec, directory),
                                       duplicate=rec["mid"] in seen))
            seen.add(rec["mid"])
        return report

    def default_cursor_path(self, reader: str) -> Path:
        """Local state inside .git, so it is never committed and each clone keeps its own."""
        safe_branch = self.store.branch.replace("/", "_")
        return self.store.common_dir() / "relay-mail" / safe_branch / f"{reader}.cursor.json"


def _now_ms() -> int:
    return int(time.time() * 1000)
