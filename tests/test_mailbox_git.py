"""Integration tests against temporary local bare repos (no network)."""

import subprocess
import threading

import pytest

from git_relay_mail import Mailbox, MailError, core, keys
from git_relay_mail.gitstore import COMMITTER as GIT_ID
from git_relay_mail.gitstore import GitBranch, GitError


def _cursor(env, name):
    return env["tmp"] / "cursors" / f"{name}.json"


def test_init_is_idempotent(shared):
    mb = Mailbox(shared("x"))
    assert mb.init() is True
    assert mb.init() is False
    assert Mailbox(shared("y")).init() is False


def test_send_requires_branch(shared):
    mb = Mailbox(shared("x"))
    with pytest.raises(MailError, match="init"):
        mb.send(install="machine-a", sender="alice", to="all", text="hi")


def test_roundtrip_between_clones(two_machines):
    env = two_machines
    rec = env["a"].send(install="machine-a", sender="alice", to="bob", text="review please",
                        private_key=env["key_a"], kind="request", topic="pr-review")
    assert rec["sigkey"] == "machine-a" and rec["mid"].endswith("-machine-a")
    res = env["b"].read("bob", _cursor(env, "bob"))
    assert res.cursor_state == "fresh"
    [m] = res.page.messages
    assert m["text"] == "review please" and m["verified"] is True
    assert m["kind"] == "request" and m["topic"] == "pr-review"
    assert env["b"].read("bob", _cursor(env, "bob")).page.messages == []


def test_reads_never_consume_for_other_readers(two_machines):
    env = two_machines
    env["a"].send(install="machine-a", sender="alice", to="all", text="broadcast",
                  private_key=env["key_a"])
    assert len(env["b"].read("bob", _cursor(env, "bob")).page.messages) == 1
    # another reader, and the same reader with a fresh cursor, still see it
    assert len(env["b"].read("builder-1", _cursor(env, "b1")).page.messages) == 1
    assert len(env["a"].read("bob", _cursor(env, "bob-elsewhere")).page.messages) == 1
    # the sender does not get its own broadcast
    assert env["a"].read("alice", _cursor(env, "alice")).page.messages == []


def test_peek_and_paging_and_ack(two_machines):
    env = two_machines
    for i in range(5):
        env["a"].send(install="machine-a", sender="alice", to="bob", text=f"m{i}",
                      private_key=env["key_a"])
    cur = _cursor(env, "bob")
    peek = env["b"].read("bob", cur, limit=2, move=False)
    assert [m["text"] for m in peek.page.messages] == ["m0", "m1"]
    first = env["b"].read("bob", cur, limit=2)
    assert [m["text"] for m in first.page.messages] == ["m0", "m1"]
    assert first.page.remaining == 3
    assert env["b"].ack("bob", cur) == 3
    assert env["b"].read("bob", cur).page.messages == []
    assert env["b"].ack("bob", cur) == 0


def test_ack_upto(two_machines):
    env = two_machines
    recs = [env["a"].send(install="machine-a", sender="alice", to="bob", text=f"m{i}",
                          private_key=env["key_a"]) for i in range(3)]
    cur = _cursor(env, "bob")
    assert env["b"].ack("bob", cur, upto=recs[0]["mid"]) == 1
    assert [m["text"] for m in env["b"].read("bob", cur).page.messages] == ["m1", "m2"]


def test_refuses_undeclared_recipient_and_undeclared_sender(two_machines):
    env = two_machines
    with pytest.raises(MailError, match="no install declares 'carol'"):
        env["a"].send(install="machine-a", sender="alice", to="carol", text="x",
                      private_key=env["key_a"])
    with pytest.raises(MailError, match="does not declare actor 'bob'"):
        env["a"].send(install="machine-a", sender="bob", to="alice", text="x",
                      private_key=env["key_a"])


def test_publish_refuses_key_swap_without_replace(two_machines):
    env = two_machines
    other = keys.raw_public(keys.generate())
    with pytest.raises(MailError, match="different key"):
        env["b"].publish_identity("machine-a", other, ["alice"])
    assert env["b"].publish_identity("machine-a", other, ["alice"], replace=True)
    # republishing the same thing is a no-op
    assert not env["b"].publish_identity("machine-a", other, ["alice"])


def test_publish_refuses_an_actor_another_install_declares(two_machines):
    env = two_machines
    with pytest.raises(MailError, match="already declared by install 'machine-a'"):
        env["b"].publish_identity("machine-b", keys.raw_public(env["key_b"]), ["bob", "alice"])
    # moving an actor works once its old install gives it up
    env["a"].publish_identity("machine-a", keys.raw_public(env["key_a"]), ["alice-2"])
    assert env["b"].publish_identity("machine-b", keys.raw_public(env["key_b"]),
                                     ["bob", "builder-1", "alice"])


def test_hand_edited_actor_claim_turns_mail_false(two_machines):
    """Someone with push access writes 'alice' into machine-b.actors by hand and signs as
    alice. The mail is False, and so is alice's own mail until identity/ is fixed."""
    env = two_machines
    env["a"].send(install="machine-a", sender="alice", to="bob", text="genuine",
                  private_key=env["key_a"])
    store = env["b"].store
    store.update(lambda tip: {"identity/machine-b.actors": "bob\nbuilder-1\nalice\n"},
                 "claim alice")
    forged = core.sign_record(core.make_record(
        mid=core.new_mid("machine-b"), at=core.utc_now_iso(), sender="alice", to="bob",
        text="claimed"), env["key_b"], "machine-b")
    _append_raw(env["b"], forged)
    page = env["b"].read("bob", _cursor(env, "bob")).page
    assert {m["text"]: m["verified"] for m in page.messages} == {"genuine": False,
                                                                  "claimed": False}
    with pytest.raises(MailError, match="more than one install"):
        env["a"].send(install="machine-a", sender="alice", to="bob", text="x",
                      private_key=env["key_a"])


def test_publish_refused_when_identities_live_elsewhere(two_machines):
    mb = Mailbox(two_machines["path_a"], identity_ref="origin/main")
    with pytest.raises(MailError, match="commit identity/ files there"):
        mb.publish_identity("machine-a", keys.raw_public(two_machines["key_a"]), ["alice"])


def _append_raw(mb: Mailbox, rec: dict, path: str | None = None):
    """Write a record directly to the branch, the way an attacker with push access could."""
    path = path or core.mail_path(rec["at"])
    mb.store.update(lambda tip: {path: mb.store.read(tip, path) + core.record_line(rec)},
                    "raw append")


def test_strict_drops_forgeries_and_suspicious_unsigned(two_machines):
    env = two_machines
    env["a"].send(install="machine-a", sender="alice", to="bob", text="genuine",
                  private_key=env["key_a"])
    # machine-b signs as alice: valid key, but machine-b does not declare alice
    at = core.utc_now_iso()
    forged = core.sign_record(core.make_record(
        mid=core.new_mid("machine-b"), at=at, sender="alice", to="bob", text="impersonated"),
        env["key_b"], "machine-b")
    _append_raw(env["b"], forged)
    # unsigned mail claiming to be alice, whose install publishes a key
    _append_raw(env["b"], core.make_record(mid=core.new_mid("machine-a"), at=at,
                                           sender="alice", to="bob", text="unsigned"))
    # unsigned mail from an actor with no key anywhere is only marked, even in strict mode
    _append_raw(env["b"], core.make_record(mid=core.new_mid("machine-q"), at=at,
                                           sender="visitor", to="bob", text="hello"))

    loose = env["b"].read("bob", _cursor(env, "loose"))
    verdicts = {m["text"]: m["verified"] for m in loose.page.messages}
    assert verdicts == {"genuine": True, "impersonated": False, "unsigned": "unsigned",
                        "hello": "unsigned"}
    strict = env["b"].read("bob", _cursor(env, "strict"), strict=True)
    assert [m["text"] for m in strict.page.messages] == ["genuine", "hello"]
    assert strict.page.dropped == 2
    assert env["b"].read("bob", _cursor(env, "strict"), strict=True).page.messages == []


def test_verified_copy_wins_over_replayed_forgery(two_machines):
    env = two_machines
    rec = env["a"].send(install="machine-a", sender="alice", to="bob", text="original",
                        private_key=env["key_a"])
    # an attacker appends a copy with the same mid but different text into an earlier file
    _append_raw(env["b"], {**rec, "text": "swapped"}, path="mail/0000-00-00.jsonl")
    [m] = env["b"].read("bob", _cursor(env, "bob")).page.messages
    assert m["text"] == "original" and m["verified"] is True
    report = env["b"].verify_all()
    assert len(report.bad) == 1 and report.bad[0].record["text"] == "swapped"
    assert sum(c.duplicate for c in report.checks) == 1


def test_malformed_lines_are_counted_not_fatal(two_machines):
    env = two_machines
    env["a"].send(install="machine-a", sender="alice", to="bob", text="ok",
                  private_key=env["key_a"])
    store = env["b"].store
    path = "mail/2000-01-01.jsonl"
    store.update(lambda tip: {path: "not json\n{\"mid\": 1}\n"}, "junk")
    res = env["b"].read("bob", _cursor(env, "bob"))
    assert [m["text"] for m in res.page.messages] == ["ok"] and res.malformed == 2
    assert env["b"].verify_all().malformed == {path: 2}


def test_hostile_files_do_not_stop_readers(two_machines):
    """A line with an unhashable sigkey and a file of invalid UTF-8 are each skipped."""
    env = two_machines
    env["a"].send(install="machine-a", sender="alice", to="bob", text="ok",
                  private_key=env["key_a"])
    bad = {**core.make_record(mid=core.new_mid("machine-a"), at=core.utc_now_iso(),
                              sender="alice", to="bob", text="x"),
           "sig": "AAAA", "sigkey": ["machine-a"]}
    _append_raw(env["b"], bad, path="mail/1999-01-01.jsonl")
    repo = env["path_b"]
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=repo,
                          input=b"\xff\xfe not utf-8\n", capture_output=True,
                          check=True).stdout.decode().strip()
    store = env["b"].store
    tip = store.fetch()
    idx = env["tmp"] / "hostile.index"
    git_env = {"GIT_INDEX_FILE": str(idx), **GIT_ID}
    store._ok("read-tree", tip, env=git_env)
    store._ok("update-index", "--add", "--cacheinfo", f"100644,{blob},mail/1998-01-01.jsonl",
              env=git_env)
    tree = store._ok("write-tree", env=git_env).strip()
    sha = store._ok("commit-tree", tree, "-p", tip, "-m", "hostile", env=git_env).strip()
    store._ok("push", "-q", "origin", f"{sha}:refs/heads/relay-mail")
    res = env["b"].read("bob", _cursor(env, "bob"))
    assert [m["text"] for m in res.page.messages] == ["ok"] and res.malformed == 2
    assert env["b"].verify_all().malformed == {"mail/1998-01-01.jsonl": 1,
                                               "mail/1999-01-01.jsonl": 1}


def test_identity_ref_reads_keys_from_another_ref(two_machines):
    """Keys can live on a protected branch instead of the mail branch."""
    env = two_machines
    rec = env["a"].send(install="machine-a", sender="alice", to="bob", text="hi",
                        private_key=env["key_a"])
    store = env["b"].store
    # build a ref whose identity/ is empty: mail no longer verifies against it
    empty = store._commit(None, {"README.md": "x"}, "empty identities")
    store.git("update-ref", "refs/heads/keys-only", empty)
    mb = Mailbox(env["path_b"], identity_ref="keys-only")
    [m] = mb.read("bob", _cursor(env, "bob")).page.messages
    assert m["mid"] == rec["mid"] and m["verified"] == "unsigned"


def test_send_does_not_touch_working_tree(two_machines):
    env = two_machines
    path = env["path_a"]
    (path / "notes.txt").write_text("uncommitted work")
    before = subprocess.run(["git", "status", "--porcelain"], cwd=path, capture_output=True,
                            text=True).stdout
    env["a"].send(install="machine-a", sender="alice", to="bob", text="x",
                  private_key=env["key_a"])
    after = subprocess.run(["git", "status", "--porcelain"], cwd=path, capture_output=True,
                           text=True).stdout
    assert before == after == "?? notes.txt\n"


def test_cursor_lives_in_git_dir(two_machines):
    p = two_machines["b"].default_cursor_path("bob")
    assert ".git" in p.parts and p.name == "bob.cursor.json"


def test_concurrent_senders_lose_no_mail(two_machines):
    """Two clones push at the same time; every message lands exactly once."""
    env = two_machines
    n = 12
    errors: list[BaseException] = []
    sent: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def run(mb, install, sender, to, key):
        mb.store.retries = 40
        try:
            barrier.wait()
            for i in range(n):
                rec = mb.send(install=install, sender=sender, to=to, text=f"{sender} {i}",
                              private_key=key)
                with lock:
                    sent.append(rec["mid"])
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=(env["a"], "machine-a", "alice", "bob", env["key_a"])),
        threading.Thread(target=run, args=(env["b"], "machine-b", "bob", "alice", env["key_b"])),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    report = env["a"].verify_all()
    mids = [c.record["mid"] for c in report.checks]
    assert sorted(mids) == sorted(sent) and len(mids) == 2 * n
    assert all(c.verdict.ok is True for c in report.checks)
    assert not any(c.duplicate for c in report.checks)
    bob = env["b"].read("bob", _cursor(env, "bob"), limit=100).page
    assert [m["text"] for m in bob.messages] == [f"alice {i}" for i in range(n)]


def test_lost_race_is_refetched_and_reappended(two_machines, monkeypatch):
    """Deterministic race: machine-b pushes between machine-a's fetch and push."""
    env = two_machines
    store_a = env["a"].store
    real_commit = store_a._commit
    calls = {"commit": 0, "push_rejected": 0}

    def commit_after_rival_push(tip, contents, message):
        calls["commit"] += 1
        if calls["commit"] == 1:
            env["b"].send(install="machine-b", sender="bob", to="alice", text="rival",
                          private_key=env["key_b"])
        return real_commit(tip, contents, message)

    real_git = store_a.git

    def counting_git(*args, **kw):
        r = real_git(*args, **kw)
        if args[0] == "push" and r.returncode != 0:
            calls["push_rejected"] += 1
        return r

    monkeypatch.setattr(store_a, "_commit", commit_after_rival_push)
    monkeypatch.setattr(store_a, "git", counting_git)
    env["a"].send(install="machine-a", sender="alice", to="bob", text="mine",
                  private_key=env["key_a"])
    assert calls == {"commit": 2, "push_rejected": 1}
    texts = sorted(c.record["text"] for c in env["b"].verify_all().checks)
    assert texts == ["mine", "rival"]


def test_push_failure_that_is_not_a_race_is_raised(two_machines):
    env = two_machines
    store = GitBranch(env["path_a"], remote="nowhere", retries=3, base_delay=0.0)
    with pytest.raises(GitError):
        store.update(lambda tip: {"x": "y"}, "msg")
