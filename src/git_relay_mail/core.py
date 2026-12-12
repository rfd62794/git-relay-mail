"""The pure core: ids, the signed payload, verdicts, de-duplication, cursors and paging.

Nothing here touches git, the filesystem or the clock unless a caller passes the time in.
The IO layer (`gitstore`, `cursorfile`, `mailbox`) feeds records in and writes results out.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from . import keys

BROADCAST = "all"
KINDS = frozenset({"request", "handoff", "verdict", "hold", "fyi"})
SIG_CONTEXT = "git-relay-mail/v1"
MAX_TOPIC = 80
MAIL_DIR = "mail"
IDENTITY_DIR = "identity"
# A cursor's floor trails the newest mail it has seen by this much, so mail minted on a
# machine whose clock runs a little behind (or pushed a little late) is still delivered.
SKEW_MS = 60 * 60 * 1000
# The fields a record may carry. Anything else on a line is ignored by readers, so an
# unsigned extra field can never ride along on a verified message.
FIELDS = ("mid", "at", "from", "to", "kind", "topic", "text", "sig", "sigkey")

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ULID_RE = re.compile(r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")


class MailError(ValueError):
    """A refused operation: bad input, an undeclared name, a malformed record."""


def valid_name(name: object) -> bool:
    """Install and actor names: lower-case letters, digits, '.', '_' and '-', 1 to 63 chars."""
    return isinstance(name, str) and _NAME_RE.fullmatch(name) is not None


def check_name(name: str, what: str = "name") -> str:
    if not valid_name(name):
        raise MailError(f"invalid {what} {name!r}: use a-z, 0-9, '.', '_' or '-' (max 63)")
    return name


# ---- ids -----------------------------------------------------------------------------------

def encode_ulid(ms: int, rand: int) -> str:
    """26 Crockford base32 chars: 48 bits of milliseconds, then 80 random bits."""
    if not (0 <= ms < 1 << 48 and 0 <= rand < 1 << 80):
        raise ValueError("ulid out of range")
    n = (ms << 80) | rand
    return "".join(_CROCKFORD[(n >> (5 * i)) & 31] for i in range(25, -1, -1))


def ulid_time_ms(ulid: str) -> int | None:
    """The millisecond timestamp inside a ULID, or None when it is not one."""
    if not isinstance(ulid, str) or not _ULID_RE.fullmatch(ulid):
        return None
    ms = 0
    for ch in ulid[:10]:
        ms = ms * 32 + _CROCKFORD.index(ch)
    return ms


class UlidGenerator:
    """Monotonic within one process: two ids minted in the same millisecond still sort in
    the order they were minted."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last = (-1, 0)

    def new(self, now_ms: int | None = None) -> str:
        ms = int(time.time() * 1000) if now_ms is None else now_ms
        with self._lock:
            last_ms, last_rand = self._last
            if ms <= last_ms:
                ms, rand = last_ms, last_rand + 1
                if rand >= 1 << 80:
                    ms, rand = ms + 1, int.from_bytes(os.urandom(10), "big") >> 1
            else:
                rand = int.from_bytes(os.urandom(10), "big") >> 1  # headroom for increments
            self._last = (ms, rand)
        return encode_ulid(ms, rand)


_ULIDS = UlidGenerator()


def new_mid(install: str, now_ms: int | None = None) -> str:
    """A message id: ``<ULID>-<install>``. Sortable by mint time, unique with no coordination.
    With an explicit `now_ms` (tests, replays) the id is random within that millisecond."""
    check_name(install, "install")
    if now_ms is None:
        return f"{_ULIDS.new()}-{install}"
    return f"{encode_ulid(now_ms, int.from_bytes(os.urandom(10), 'big'))}-{install}"


def split_mid(mid: object) -> tuple[str, str] | None:
    """(ulid, install) for a well-formed mid, else None."""
    if not isinstance(mid, str) or len(mid) < 28 or mid[26] != "-":
        return None
    ulid, install = mid[:26], mid[27:]
    if ulid_time_ms(ulid) is None or not valid_name(install):
        return None
    return ulid, install


def mid_time_ms(mid: str) -> int | None:
    parts = split_mid(mid)
    return ulid_time_ms(parts[0]) if parts else None


def utc_now_iso(now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    return now.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ---- records -------------------------------------------------------------------------------

def signed_payload(rec: dict) -> bytes:
    """The exact bytes a signature covers: canonical JSON (sorted keys, no spaces, UTF-8) of
    a context tag plus every field a reader sees: mid, at, from, to, kind, topic and text.
    An absent optional field is signed as null, so it cannot be added later either."""
    body = {
        "ctx": SIG_CONTEXT,
        "mid": rec.get("mid"),
        "at": rec.get("at"),
        "from": rec.get("from"),
        "to": rec.get("to"),
        "kind": rec.get("kind"),
        "topic": rec.get("topic"),
        "text": rec.get("text"),
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def make_record(*, mid: str, at: str, sender: str, to: str, text: str,
                kind: str | None = None, topic: str | None = None) -> dict:
    """An unsigned record, validated. Optional fields are left out when empty."""
    check_name(sender, "sender")
    if to != BROADCAST:
        check_name(to, "recipient")
    if split_mid(mid) is None:
        raise MailError(f"invalid mid {mid!r}")
    if not isinstance(text, str) or not text:
        raise MailError("text must be a non-empty string")
    rec = {"mid": mid, "at": at, "from": sender, "to": to}
    if kind is not None:
        if kind not in KINDS:
            raise MailError(f"kind must be one of {sorted(KINDS)}, not {kind!r}")
        rec["kind"] = kind
    if topic:
        if len(topic) > MAX_TOPIC:
            raise MailError(f"topic is longer than {MAX_TOPIC} characters")
        rec["topic"] = topic
    rec["text"] = text
    return rec


def sign_record(rec: dict, private_key, install: str) -> dict:
    """`rec` plus `sig` and `sigkey`. The mid must have been minted for this install."""
    parts = split_mid(rec.get("mid"))
    if parts is None or parts[1] != install:
        raise MailError("a message is signed by the install that minted its mid")
    return {**rec, "sig": keys.sign(signed_payload(rec), private_key), "sigkey": install}


def well_formed(rec: object) -> bool:
    """Has the fields every reader relies on, with the right types. Anyone who can push
    can write any line, so a record that would trip up a reader is refused here."""
    if not isinstance(rec, dict):
        return False
    if any(not isinstance(rec.get(k), str) for k in ("mid", "at", "from", "to", "text")):
        return False
    if any(k in rec and not isinstance(rec[k], str) for k in ("kind", "topic", "sig", "sigkey")):
        return False
    if not valid_name(rec["from"]) or not (rec["to"] == BROADCAST or valid_name(rec["to"])):
        return False
    return split_mid(rec["mid"]) is not None


def parse_lines(text: str) -> tuple[list[dict], int]:
    """(records, count of lines that were not well-formed records) from a JSONL body."""
    out, bad = [], 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if well_formed(rec):
            out.append({k: rec[k] for k in FIELDS if k in rec})
        else:
            bad += 1
    return out, bad


def record_line(rec: dict) -> str:
    return json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"


def mail_path(at: str) -> str:
    """One file per UTC day of the message's `at`."""
    return f"{MAIL_DIR}/{at[:10]}.jsonl"


# ---- identity and verdicts -----------------------------------------------------------------

@dataclass(frozen=True)
class Directory:
    """Who is who: each install's public key and the actor names it declares."""

    keys: dict[str, bytes] = field(default_factory=dict)
    actors: dict[str, frozenset[str]] = field(default_factory=dict)

    def declared(self) -> set[str]:
        return set().union(*self.actors.values()) if self.actors else set()

    def declares(self, install: str, actor: str) -> bool:
        return actor in self.actors.get(install, frozenset())

    def owners(self, actor: str) -> list[str]:
        """Every install that declares `actor`. More than one means nobody owns it."""
        return sorted(inst for inst, names in self.actors.items() if actor in names)

    def actor_has_key(self, actor: str) -> bool:
        """Does some install that declares `actor` have a published key? Then mail from
        that actor is expected to be signed."""
        return any(actor in names for inst, names in self.actors.items() if inst in self.keys)


def parse_actors(text: str) -> frozenset[str]:
    """One actor name per line; blank lines and '#' comments ignored; invalid names skipped."""
    names = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line != BROADCAST and valid_name(line):
            names.add(line)
    return frozenset(names)


@dataclass(frozen=True)
class Verdict:
    ok: bool | str  # True, False or "unsigned"
    reason: str


def verdict(rec: dict, directory: Directory) -> Verdict:
    """True: a published key verifies the signature, that install is the only one that
    declares the `from` actor, and the mid was minted by that install. False: any of
    those fails. "unsigned": no signature, or the signing install has no published key.

    An actor declared by two installs belongs to neither: otherwise any install could
    speak for any actor just by listing it in its own `.actors` file."""
    sig, signer = rec.get("sig"), rec.get("sigkey")
    if not sig or not signer:
        return Verdict("unsigned", "no signature")
    if signer not in directory.keys:
        return Verdict("unsigned", f"no published key for install {signer!r}")
    if not keys.verify(signed_payload(rec), sig, directory.keys[signer]):
        return Verdict(False, "bad signature")
    sender = rec.get("from")
    if not directory.declares(signer, sender):
        return Verdict(False, f"install {signer!r} does not declare actor {sender!r}")
    owners = directory.owners(sender)
    if len(owners) > 1:
        return Verdict(False, f"actor {sender!r} is declared by more than one install "
                              f"({', '.join(owners)})")
    parts = split_mid(rec.get("mid"))
    if parts is None or parts[1] != signer:
        return Verdict(False, f"mid was not minted by install {signer!r}")
    return Verdict(True, f"signed by {signer}")


def strict_drops(rec: dict, v: Verdict, directory: Directory) -> bool:
    """Strict reads drop bad signatures, and unsigned mail from an actor whose install has
    published a key (that actor can sign, so an unsigned copy is suspect)."""
    return v.ok is False or (v.ok == "unsigned" and directory.actor_has_key(rec.get("from", "")))


def dedupe(records: Iterable[dict], directory: Directory) -> list[dict]:
    """One record per mid, sorted by mid. When copies disagree, a verified copy wins over
    an unverified one; otherwise the first copy seen wins."""
    best: dict[str, tuple[dict, bool]] = {}
    for rec in records:
        mid = rec["mid"]
        good = verdict(rec, directory).ok is True
        if mid not in best or (good and not best[mid][1]):
            best[mid] = (rec, good)
    return [best[mid][0] for mid in sorted(best)]


# ---- cursors and paging --------------------------------------------------------------------

@dataclass(frozen=True)
class Cursor:
    """A reader's position: every mid at or below `floor` has been read, plus the mids in
    `seen` above it. The floor trails the newest mail by SKEW_MS (see `advance`)."""

    floor: str = ""
    seen: frozenset[str] = frozenset()

    def is_new(self, mid: str) -> bool:
        return mid > self.floor and mid not in self.seen

    def advance(self, mids: Iterable[str], now_ms: int, skew_ms: int = SKEW_MS) -> Cursor:
        """Mark `mids` read. The floor moves to (newest mid time - skew), never backwards.
        A mid dated after `now_ms` counts as `now_ms`, so the floor never passes
        now - skew: a sender whose clock runs ahead (or a forged far-future mid) cannot
        shrink the window in which late mail from everyone else is still delivered."""
        mids = list(mids)
        floor = self.floor
        times = [min(t, now_ms) for t in map(mid_time_ms, mids) if t is not None]
        if times:
            floor = max(floor, encode_ulid(max(0, max(times) - skew_ms), 0))
        seen = {m for m in set(self.seen) | set(mids) if m > floor}
        return Cursor(floor, frozenset(seen))

    def to_json(self) -> dict:
        return {"floor": self.floor, "seen": sorted(self.seen)}

    @classmethod
    def from_json(cls, data: object) -> Cursor:
        if not isinstance(data, dict) or not isinstance(data.get("floor", ""), str):
            raise MailError("not a cursor")
        seen = data.get("seen", [])
        if not isinstance(seen, list) or not all(isinstance(m, str) for m in seen):
            raise MailError("not a cursor")
        return cls(data.get("floor", ""), frozenset(seen))


def addressed_to(rec: dict, reader: str) -> bool:
    """Mail to the reader by name, or to "all" from someone else."""
    return rec["to"] == reader or (rec["to"] == BROADCAST and rec["from"] != reader)


@dataclass
class Page:
    messages: list[dict]  # each record plus "verified" and "reason"
    remaining: int        # new messages this page left out
    dropped: int          # strict mode: messages dropped (and marked read) on this page
    consumed: list[str]   # mids the cursor should move past


def select(records: list[dict], *, reader: str, cursor: Cursor, directory: Directory,
           strict: bool = False, limit: int = 50) -> Page:
    """The next page of new mail for `reader`, oldest first. `records` must already be
    de-duplicated and sorted. The cursor should move only past `consumed`, which never
    includes a message the page did not show (or, in strict mode, drop)."""
    if limit < 1:
        raise MailError("limit must be at least 1")
    shown: list[dict] = []
    consumed: list[str] = []
    dropped = remaining = 0
    for rec in records:
        if not addressed_to(rec, reader) or not cursor.is_new(rec["mid"]):
            continue
        v = verdict(rec, directory)
        drop = strict and strict_drops(rec, v, directory)
        if len(shown) >= limit:
            remaining += 0 if drop else 1
            continue
        consumed.append(rec["mid"])
        if drop:
            dropped += 1
        else:
            shown.append({**rec, "verified": v.ok, "reason": v.reason})
    return Page(shown, remaining, dropped, consumed)
