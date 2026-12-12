import io
import json

import pytest

from git_relay_mail import Mailbox, core
from git_relay_mail.cli import main, render


@pytest.fixture
def cli(shared, tmp_path, monkeypatch, capsys):
    a, b = shared("a"), shared("b")
    for var in ("RELAY_MAIL_INSTALL", "RELAY_MAIL_ACTOR", "RELAY_MAIL_KEY_DIR"):
        monkeypatch.delenv(var, raising=False)

    def run(repo, *argv, key_dir=None):
        capsys.readouterr()
        args = ["--repo", str(repo)]
        if key_dir:
            args += ["--key-dir", str(key_dir)]
        code = main(args + list(argv))
        out = capsys.readouterr()
        return code, out.out, out.err

    run.a, run.b = a, b
    run.keys_a, run.keys_b = tmp_path / "keys-a", tmp_path / "keys-b"
    return run


def _setup(cli):
    assert cli(cli.a, "init")[0] == 0
    assert cli(cli.a, "keygen", "--install", "machine-a", "--actor", "alice", "--publish",
               key_dir=cli.keys_a)[0] == 0
    assert cli(cli.b, "keygen", "--install", "machine-b", "--actor", "bob", "--publish",
               key_dir=cli.keys_b)[0] == 0


def test_full_flow(cli):
    _setup(cli)
    code, out, _ = cli(cli.a, "send", "--install", "machine-a", "--as", "alice", "--to", "bob",
                       "--kind", "request", "please review", key_dir=cli.keys_a)
    assert code == 0 and out.startswith("sent ") and "alice -> bob" in out

    code, out, _ = cli(cli.b, "read", "--as", "bob", "--json")
    data = json.loads(out)
    assert code == 0 and data["remaining"] == 0 and data["cursor_state"] == "fresh"
    [m] = data["messages"]
    assert m["text"] == "please review" and m["verified"] is True

    assert "no new mail" in cli(cli.b, "read", "--as", "bob")[1]
    code, out, _ = cli(cli.b, "verify")
    assert code == 0 and "1 signed, 0 bad, 0 unsigned" in out


def test_ack_and_limit(cli):
    _setup(cli)
    for i in range(3):
        cli(cli.a, "send", "--install", "machine-a", "--as", "alice", "--to", "bob", f"m{i}",
            key_dir=cli.keys_a)
    code, out, _ = cli(cli.b, "read", "--as", "bob", "--limit", "1")
    assert "m0" in out and "2 more new message(s)" in out
    assert "marked 2 message(s) read" in cli(cli.b, "ack", "--as", "bob")[1]
    assert "no new mail" in cli(cli.b, "read", "--as", "bob")[1]


def test_text_file_and_stdin(cli, tmp_path, monkeypatch):
    _setup(cli)
    f = tmp_path / "msg.txt"
    f.write_text('line one\nquotes "and" $vars\n')
    assert cli(cli.a, "send", "--install", "machine-a", "--as", "alice", "--to", "bob",
               "--text-file", str(f), key_dir=cli.keys_a)[0] == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("from stdin\n"))
    assert cli(cli.a, "send", "--install", "machine-a", "--as", "alice", "--to", "bob", "-",
               key_dir=cli.keys_a)[0] == 0
    texts = [m["text"] for m in json.loads(cli(cli.b, "read", "--as", "bob", "--json")[1])
             ["messages"]]
    assert texts == ['line one\nquotes "and" $vars', "from stdin"]


def test_errors_exit_2(cli):
    _setup(cli)
    code, _, err = cli(cli.a, "send", "--install", "machine-a", "--as", "alice", "--to",
                       "nobody", "x", key_dir=cli.keys_a)
    assert code == 2 and "no install declares 'nobody'" in err
    code, _, err = cli(cli.a, "send", "--as", "alice", "--to", "bob", "x", key_dir=cli.keys_a)
    assert code == 2 and "--install is required" in err
    code, _, err = cli(cli.a, "send", "--install", "machine-z", "--to", "bob", "x",
                       key_dir=cli.keys_a)
    assert code == 2 and "cannot read private key" in err
    code, _, err = cli(cli.a, "read")
    assert code == 2 and "--as is required" in err


def test_keygen_refuses_key_inside_repo(cli):
    assert cli(cli.a, "init")[0] == 0
    code, _, err = cli(cli.a, "keygen", "--install", "machine-a", key_dir=cli.a / "keys")
    assert code == 2 and "inside the repository" in err
    assert not (cli.a / "keys").exists()


def test_keygen_without_publish_prints_files_then_publish(cli):
    assert cli(cli.a, "init")[0] == 0
    code, out, _ = cli(cli.a, "keygen", "--install", "machine-a", "--actor", "alice",
                       key_dir=cli.keys_a)
    assert code == 0 and "relay-mail-ed25519 " in out and "relay-mail publish" in out
    code, out, _ = cli(cli.a, "publish", "--install", "machine-a", "--actor", "alice",
                       "--actor", "verifier-a", key_dir=cli.keys_a)
    assert code == 0 and "published identity" in out
    assert "already up to date" in cli(cli.a, "publish", "--install", "machine-a", "--actor",
                                       "alice", "--actor", "verifier-a",
                                       key_dir=cli.keys_a)[1]


def test_verify_exit_1_on_bad_signature(cli):
    _setup(cli)
    cli(cli.a, "send", "--install", "machine-a", "--as", "alice", "--to", "bob", "real",
        key_dir=cli.keys_a)
    mb = Mailbox(cli.b)
    store = mb.store
    tip = store.fetch()
    [path] = store.files(tip, "mail")
    body = store.read(tip, path).replace('"text":"real"', '"text":"fake"')
    store.update(lambda t: {path: body}, "tamper")
    code, out, _ = cli(cli.b, "verify")
    assert code == 1 and "bad signature" in out
    code, out, _ = cli(cli.b, "read", "--as", "bob", "--strict")
    assert "dropped by --strict" in out and "fake" not in out


def test_unsigned_send_and_render_marks(cli):
    _setup(cli)
    code, out, _ = cli(cli.a, "send", "--install", "machine-a", "--as", "alice", "--to", "bob",
                       "--unsigned", "plain")
    assert code == 0 and "(unsigned)" in out
    assert "[unsigned: no signature]" in cli(cli.b, "read", "--as", "bob")[1]


def test_render_strips_terminal_escapes():
    rec = core.make_record(mid=core.new_mid("machine-a"), at="t", sender="alice", to="bob",
                           text="hi\x1b[2J\x07there\nnext", topic="t\x1b]0;x")
    out = render({**rec, "verified": False, "reason": "bad signature"})
    assert "\x1b" not in out and "\x07" not in out
    assert "BAD SIGNATURE" in out and "\n    next" in out


def test_render_header_cannot_fake_a_second_line():
    rec = core.make_record(mid=core.new_mid("machine-a"), at="2026-01-01T00:00:00Z\n    x",
                           sender="alice", to="bob", text="body", topic="a\nb\u202e")
    head, body = render({**rec, "verified": "unsigned", "reason": "no signature"}).split("\n")
    assert "\u202e" not in head and body == "    body"


def test_read_json_is_ascii(cli):
    _setup(cli)
    cli(cli.a, "send", "--install", "machine-a", "--as", "alice", "--to", "bob",
        "caf\u00e9 \u009b31m", key_dir=cli.keys_a)
    out = cli(cli.b, "read", "--as", "bob", "--json")[1]
    assert out.isascii() and json.loads(out)["messages"][0]["text"] == "caf\u00e9 \u009b31m"
