import subprocess
from pathlib import Path

import pytest

from git_relay_mail import Mailbox, keys


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return r.stdout


@pytest.fixture
def shared(tmp_path: Path):
    """A bare 'shared' repo and a factory for clones of it. Local only, no network."""
    bare = tmp_path / "shared.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))

    def clone(name: str) -> Path:
        path = tmp_path / name
        _git(tmp_path, "clone", "-q", str(bare), str(path))
        return path

    clone.bare = bare
    return clone


@pytest.fixture
def two_machines(shared, tmp_path):
    """Two clones with the mail branch created and two published identities:
    machine-a speaks for alice, machine-b speaks for bob and builder-1."""
    a, b = shared("a"), shared("b")
    mb_a, mb_b = Mailbox(a, base_delay=0.01), Mailbox(b, base_delay=0.01)
    assert mb_a.init() is True
    key_a, key_b = keys.generate(), keys.generate()
    mb_a.publish_identity("machine-a", keys.raw_public(key_a), ["alice"])
    mb_b.publish_identity("machine-b", keys.raw_public(key_b), ["bob", "builder-1"])
    return {"a": mb_a, "b": mb_b, "key_a": key_a, "key_b": key_b, "tmp": tmp_path,
            "path_a": a, "path_b": b}
