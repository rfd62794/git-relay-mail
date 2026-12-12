import json
import os
import stat

import pytest

from git_relay_mail import core, cursorfile, keys
from git_relay_mail.core import Cursor


def test_pub_line_roundtrip():
    k = keys.generate()
    raw, install = keys.parse_pub(keys.pub_line(keys.raw_public(k), "machine-a"))
    assert raw == keys.raw_public(k) and install == "machine-a"


@pytest.mark.parametrize("line", ["", "ssh-ed25519 AAAA machine-a", "relay-mail-ed25519 !!! x",
                                  "relay-mail-ed25519 AAAA machine-a",
                                  "relay-mail-ed25519 a b c"])
def test_bad_pub_lines(line):
    with pytest.raises(keys.KeyFileError):
        keys.parse_pub(line)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_private_key_is_0600_and_never_overwritten(tmp_path):
    path = tmp_path / "keys" / "machine-a.key"
    k = keys.generate()
    keys.write_private(path, k)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) & 0o077 == 0
    assert keys.raw_private(keys.load_private(path)) == keys.raw_private(k)
    with pytest.raises(keys.KeyFileError):
        keys.write_private(path, keys.generate())


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_loose_permissions_refused(tmp_path):
    path = keys.write_private(tmp_path / "k.key", keys.generate())
    path.chmod(0o644)
    with pytest.raises(keys.KeyFileError, match="chmod 600"):
        keys.load_private(path)


def test_missing_or_garbage_private_key(tmp_path):
    with pytest.raises(keys.KeyFileError):
        keys.load_private(tmp_path / "nope.key")
    bad = tmp_path / "bad.key"
    bad.write_text("aGVsbG8=\n")
    bad.chmod(0o600)
    with pytest.raises(keys.KeyFileError):
        keys.load_private(bad)


def test_verify_never_raises():
    k = keys.generate()
    pub = keys.raw_public(k)
    sig = keys.sign(b"data", k)
    assert keys.verify(b"data", sig, pub)
    assert not keys.verify(b"other", sig, pub)
    for junk in (None, "", "not base64!", 123, sig[:-4]):
        assert keys.verify(b"data", junk, pub) is False
    assert keys.verify(b"data", sig, b"short") is False


# ---- cursor file ---------------------------------------------------------------------------

def _cursor(n=1):
    return Cursor().advance([core.new_mid("machine-a", 1_800_000_000_000 + i)
                             for i in range(n)], now_ms=1_800_000_000_000)


def test_fresh_then_saved(tmp_path):
    path = tmp_path / "c" / "bob.cursor.json"
    assert cursorfile.load(path) == (Cursor(), "fresh")
    cursorfile.save(path, _cursor())
    cur, state = cursorfile.load(path)
    assert state == "ok" and cur.seen


def test_backup_used_when_main_file_is_corrupt(tmp_path):
    path = tmp_path / "bob.cursor.json"
    first, second = _cursor(1), _cursor(2)
    cursorfile.save(path, first)
    cursorfile.save(path, second)  # first is now the .bak
    path.write_text("{ torn write")
    cur, state = cursorfile.load(path)
    assert state == "recovered" and cur == first
    path.unlink()
    assert cursorfile.load(path) == (first, "recovered")


def test_corrupt_without_backup_starts_over(tmp_path):
    path = tmp_path / "bob.cursor.json"
    path.write_text("[]")
    assert cursorfile.load(path) == (Cursor(), "corrupt")


def test_save_over_corrupt_file_keeps_good_backup(tmp_path):
    path = tmp_path / "bob.cursor.json"
    good = _cursor(1)
    cursorfile.save(path, good)
    cursorfile.save(path, _cursor(2))
    path.write_text("garbage")
    cursorfile.save(path, _cursor(3))  # must not replace the good .bak with garbage
    bak = path.with_name(path.name + ".bak")
    assert Cursor.from_json(json.loads(bak.read_text())) == good
    assert not list(tmp_path.glob("*.tmp"))
