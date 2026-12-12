import json

import pytest

from git_relay_mail import core, keys
from git_relay_mail.core import Cursor, Directory, MailError

NOW = 1_800_000_000_000  # a fixed "now" in ms


def _setup():
    ka, kb = keys.generate(), keys.generate()
    directory = Directory(
        keys={"machine-a": keys.raw_public(ka), "machine-b": keys.raw_public(kb)},
        actors={"machine-a": frozenset({"alice"}), "machine-b": frozenset({"bob"}),
                "machine-c": frozenset({"carol"})},  # declared, but no key published
    )
    return ka, kb, directory


def _msg(install="machine-a", sender="alice", to="bob", text="hi", ms=NOW, key=None, **kw):
    rec = core.make_record(mid=core.new_mid(install, ms), at="2027-01-15T08:00:00.000Z",
                           sender=sender, to=to, text=text, **kw)
    return core.sign_record(rec, key, install) if key is not None else rec


# ---- ids -----------------------------------------------------------------------------------

def test_ulid_roundtrip_and_order():
    a = core.encode_ulid(NOW, 5)
    assert len(a) == 26 and core.ulid_time_ms(a) == NOW
    assert core.encode_ulid(NOW, 5) < core.encode_ulid(NOW + 1, 0)
    assert core.ulid_time_ms("not-a-ulid") is None


def test_mids_are_monotonic_within_one_millisecond():
    gen = core.UlidGenerator()
    ids = [gen.new(NOW) for _ in range(200)]
    assert ids == sorted(ids) and len(set(ids)) == 200
    assert gen.new(NOW - 50) > ids[-1]  # a clock step backwards never reorders
    mids = [core.new_mid("machine-a") for _ in range(200)]
    assert mids == sorted(mids) and len(set(mids)) == 200


def test_split_mid():
    mid = core.new_mid("builder-1", NOW)
    ulid, install = core.split_mid(mid)
    assert install == "builder-1" and core.ulid_time_ms(ulid) == NOW
    for bad in ("", "x" * 30, mid.replace("-", "_", 1), mid + "\n", mid[:26] + "-BAD", None):
        assert core.split_mid(bad) is None


@pytest.mark.parametrize("name", ["", "Alice", "all ", "a/b", "-x", "x" * 64, "a\n"])
def test_bad_names_refused(name):
    with pytest.raises(MailError):
        core.check_name(name)


# ---- records -------------------------------------------------------------------------------

def test_make_record_validates():
    mid = core.new_mid("machine-a")
    with pytest.raises(MailError):
        core.make_record(mid=mid, at="t", sender="alice", to="bob", text="x", kind="shout")
    with pytest.raises(MailError):
        core.make_record(mid=mid, at="t", sender="alice", to="bob", text="")
    with pytest.raises(MailError):
        core.make_record(mid=mid, at="t", sender="alice", to="bob", text="x", topic="t" * 81)
    with pytest.raises(MailError):
        core.make_record(mid="bogus", at="t", sender="alice", to="bob", text="x")
    rec = core.make_record(mid=mid, at="t", sender="alice", to="all", text="x")
    assert "kind" not in rec and "topic" not in rec


def test_signed_payload_is_canonical():
    rec = _msg(kind="request")
    shuffled = dict(reversed(list(rec.items())))
    assert core.signed_payload(rec) == core.signed_payload(shuffled)
    body = json.loads(core.signed_payload(rec))
    assert body["ctx"] == core.SIG_CONTEXT
    assert set(body) == {"ctx", "mid", "at", "from", "to", "kind", "topic", "text"}


def test_sign_requires_own_mid():
    ka, _, _ = _setup()
    rec = _msg(install="machine-b")
    with pytest.raises(MailError):
        core.sign_record(rec, ka, "machine-a")


def test_parse_lines_skips_garbage():
    good = core.record_line(_msg())
    recs, bad = core.parse_lines(good + "not json\n[1,2]\n{\"mid\": 3}\n\n" + good)
    assert len(recs) == 2 and bad == 3


@pytest.mark.parametrize("change", [
    {"sigkey": ["machine-a"]}, {"sig": {"x": 1}}, {"kind": 3}, {"topic": None},
    {"from": "alice\n    fake header"}, {"from": "Alice"}, {"to": "bob [signed by x]"},
])
def test_hostile_field_types_and_names_are_malformed(change):
    """Anyone with push access can write any line; one bad line must not crash readers."""
    recs, bad = core.parse_lines(json.dumps({**_msg(), "sig": "AAAA", "sigkey": "machine-a",
                                             **change}) + "\n")
    assert recs == [] and bad == 1


def test_unknown_fields_are_dropped_on_parse():
    ka, _, d = _setup()
    line = json.dumps({**_msg(key=ka), "verified": True, "run": "rm -rf /"})
    [rec] = core.parse_lines(line)[0]
    assert "run" not in rec and "verified" not in rec and core.verdict(rec, d).ok is True


# ---- verdicts ------------------------------------------------------------------------------

def test_verdict_true():
    ka, _, d = _setup()
    v = core.verdict(_msg(key=ka), d)
    assert v.ok is True and "machine-a" in v.reason


@pytest.mark.parametrize("field,value", [
    ("text", "tampered"), ("to", "carol"), ("at", "2030-01-01T00:00:00.000Z"),
    ("kind", "verdict"), ("topic", "other"),
])
def test_any_signed_field_change_fails(field, value):
    ka, _, d = _setup()
    rec = _msg(key=ka, kind="fyi")
    rec[field] = value
    assert core.verdict(rec, d).ok is False


def test_topic_is_signed_and_cannot_be_added_later():
    ka, _, d = _setup()
    rec = _msg(key=ka, topic="release")
    assert core.verdict({**rec, "topic": "something else"}, d).ok is False
    assert core.verdict({k: v for k, v in rec.items() if k != "topic"}, d).ok is False
    assert core.verdict({**_msg(key=ka), "topic": "added"}, d).ok is False


def test_actor_binding_blocks_impersonation():
    """machine-b has a valid key but does not declare alice: signing as alice is False."""
    _, kb, d = _setup()
    rec = _msg(install="machine-b", sender="alice", key=kb)
    v = core.verdict(rec, d)
    assert v.ok is False and "does not declare" in v.reason


def test_actor_declared_by_two_installs_belongs_to_neither():
    """machine-b lists alice in its own .actors file: alice's mail no longer verifies,
    from either install, so claiming an actor cannot silently take it over."""
    ka, kb, d = _setup()
    d = Directory(keys=d.keys, actors={**d.actors, "machine-b": frozenset({"bob", "alice"})})
    assert d.owners("alice") == ["machine-a", "machine-b"]
    for install, key in (("machine-a", ka), ("machine-b", kb)):
        v = core.verdict(_msg(install=install, sender="alice", key=key), d)
        assert v.ok is False and "more than one install" in v.reason
    assert core.verdict(_msg(install="machine-b", sender="bob", key=kb), d).ok is True


def test_mid_must_match_signer():
    ka, _, d = _setup()
    rec = _msg(key=ka)
    other = core.new_mid("machine-b", NOW)
    forged = {**rec, "mid": other}
    # changing the mid alone breaks the signature (mid is signed) ...
    assert core.verdict(forged, d).ok is False
    # ... and a record honestly signed over a foreign mid is refused too
    resigned = {**core.make_record(mid=other, at=rec["at"], sender="alice", to="bob",
                                   text="hi"), "sigkey": "machine-a"}
    resigned["sig"] = keys.sign(core.signed_payload(resigned), ka)
    v = core.verdict(resigned, d)
    assert v.ok is False and "mid" in v.reason


def test_wrong_key_and_garbage_signature():
    _, kb, d = _setup()
    # signed with machine-b's key while claiming to be machine-a
    rec = {**_msg(), "sig": keys.sign(core.signed_payload(_msg()), kb), "sigkey": "machine-a"}
    assert core.verdict(rec, d).ok is False
    assert core.verdict({**_msg(), "sig": "%%%", "sigkey": "machine-a"}, d).ok is False
    assert core.verdict({**_msg(), "sig": 12, "sigkey": "machine-a"}, d).ok is False


def test_unsigned_verdicts():
    _, _, d = _setup()
    assert core.verdict(_msg(), d) == core.Verdict("unsigned", "no signature")
    unknown = {**_msg(), "sig": "AAAA", "sigkey": "machine-z"}
    assert core.verdict(unknown, d).ok == "unsigned"


def test_strict_drop_rules():
    ka, _, d = _setup()
    bad = {**_msg(key=ka), "text": "changed"}
    assert core.strict_drops(bad, core.verdict(bad, d), d)
    unsigned_alice = _msg()  # alice's install has a key: unsigned mail from her is suspect
    assert core.strict_drops(unsigned_alice, core.verdict(unsigned_alice, d), d)
    unsigned_carol = _msg(install="machine-c", sender="carol")  # carol has no key yet
    assert not core.strict_drops(unsigned_carol, core.verdict(unsigned_carol, d), d)
    good = _msg(key=ka)
    assert not core.strict_drops(good, core.verdict(good, d), d)


def test_dedupe_prefers_verified_copy_and_sorts():
    ka, _, d = _setup()
    good = _msg(key=ka, ms=NOW + 5)
    forged = {**good, "text": "forged copy"}
    older = _msg(key=ka, ms=NOW)
    out = core.dedupe([forged, good, older, good], d)
    assert [r["mid"] for r in out] == [older["mid"], good["mid"]]
    assert out[1]["text"] == "hi"


# ---- cursors and paging --------------------------------------------------------------------

def test_cursor_advance_trails_by_skew():
    mids = [core.new_mid("machine-a", NOW + i) for i in range(3)]
    cur = Cursor().advance(mids, now_ms=NOW + 10)
    assert core.ulid_time_ms(cur.floor) == NOW + 2 - core.SKEW_MS
    assert not any(cur.is_new(m) for m in mids)
    # mail minted a little earlier by a slow clock, pushed later, is still new
    late = core.new_mid("machine-b", NOW - 10_000)
    assert cur.is_new(late)
    # far older than the skew window: considered already read
    ancient = core.new_mid("machine-b", NOW - 2 * core.SKEW_MS)
    assert not cur.is_new(ancient)


def test_cursor_never_moves_backwards_and_prunes_seen():
    new = [core.new_mid("machine-a", NOW + 3 * core.SKEW_MS)]
    cur = Cursor().advance(new, now_ms=NOW + 3 * core.SKEW_MS)
    floor = cur.floor
    cur2 = cur.advance([core.new_mid("machine-a", NOW)], now_ms=NOW + 3 * core.SKEW_MS)
    assert cur2.floor == floor
    assert all(m > cur2.floor for m in cur2.seen)


def test_future_mid_cannot_hide_later_mail():
    future = core.new_mid("machine-z", NOW + 100 * 86_400_000)
    cur = Cursor().advance([future], now_ms=NOW)
    assert core.ulid_time_ms(cur.floor) == NOW - core.SKEW_MS and not cur.is_new(future)
    assert cur.is_new(core.new_mid("machine-a", NOW + 1))
    assert cur.is_new(core.new_mid("machine-a", NOW - core.SKEW_MS + 1000))


def test_sender_clock_ahead_does_not_shrink_the_skew_window():
    """machine-z's clock is 50 minutes fast. Reading its mail must not make a message that
    machine-a minted 20 minutes ago (and pushed late) count as already read."""
    fast = core.new_mid("machine-z", NOW + 50 * 60_000)
    cur = Cursor().advance([fast], now_ms=NOW)
    assert core.ulid_time_ms(cur.floor) <= NOW - core.SKEW_MS
    assert cur.is_new(core.new_mid("machine-a", NOW - 20 * 60_000))


def test_cursor_json_roundtrip_and_rejects_junk():
    cur = Cursor().advance([core.new_mid("machine-a", NOW)], now_ms=NOW)
    assert Cursor.from_json(json.loads(json.dumps(cur.to_json()))) == cur
    for junk in (None, [], {"floor": 3}, {"floor": "", "seen": "x"}, {"seen": [1]}):
        with pytest.raises(MailError):
            Cursor.from_json(junk)


def test_addressing():
    assert core.addressed_to(_msg(to="bob"), "bob")
    assert not core.addressed_to(_msg(to="bob"), "carol")
    assert core.addressed_to(_msg(to="all"), "bob")
    assert not core.addressed_to(_msg(to="all"), "alice")  # your own broadcast


def test_select_pages_with_remaining():
    ka, _, d = _setup()
    recs = core.dedupe([_msg(key=ka, ms=NOW + i, text=f"m{i}") for i in range(5)], d)
    page = core.select(recs, reader="bob", cursor=Cursor(), directory=d, limit=2)
    assert [m["text"] for m in page.messages] == ["m0", "m1"]
    assert page.remaining == 3 and page.consumed == [r["mid"] for r in recs[:2]]
    assert all(m["verified"] is True for m in page.messages)
    cur = Cursor().advance(page.consumed, now_ms=NOW)
    page2 = core.select(recs, reader="bob", cursor=cur, directory=d, limit=10)
    assert [m["text"] for m in page2.messages] == ["m2", "m3", "m4"]
    assert page2.remaining == 0
    with pytest.raises(MailError):
        core.select(recs, reader="bob", cursor=Cursor(), directory=d, limit=0)


def test_select_strict_drops_and_consumes_only_within_page():
    ka, _, d = _setup()
    good1 = _msg(key=ka, ms=NOW, text="good1")
    forged = {**_msg(key=ka, ms=NOW + 1), "text": "forged"}
    good2 = _msg(key=ka, ms=NOW + 2, text="good2")
    forged2 = {**_msg(key=ka, ms=NOW + 3), "text": "forged2"}
    recs = core.dedupe([good1, forged, good2, forged2], d)

    loose = core.select(recs, reader="bob", cursor=Cursor(), directory=d)
    assert [m["verified"] for m in loose.messages] == [True, False, True, False]

    strict = core.select(recs, reader="bob", cursor=Cursor(), directory=d, strict=True, limit=1)
    assert [m["text"] for m in strict.messages] == ["good1"]
    assert strict.remaining == 1 and strict.dropped == 0
    assert strict.consumed == [good1["mid"]]  # nothing past the page is marked read

    strict_all = core.select(recs, reader="bob", cursor=Cursor(), directory=d, strict=True)
    assert [m["text"] for m in strict_all.messages] == ["good1", "good2"]
    assert strict_all.dropped == 2 and len(strict_all.consumed) == 4
