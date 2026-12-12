"""Ed25519 keys: generate, store, load, sign and verify.

Public key file (committed to the mail branch as ``identity/<install>.pub``)::

    relay-mail-ed25519 <base64 of the 32-byte public key> <install>

Private key file (never committed): the base64 of the 32-byte private key, mode 0600.
"""

from __future__ import annotations

import base64
import binascii
import os
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

PUB_PREFIX = "relay-mail-ed25519"


class KeyFileError(ValueError):
    """A key file that is missing, malformed or unsafe."""


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: str) -> bytes:
    try:
        return base64.b64decode(text.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise KeyFileError("not valid base64") from exc


def generate() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def raw_public(private_key: Ed25519PrivateKey) -> bytes:
    return private_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def raw_private(private_key: Ed25519PrivateKey) -> bytes:
    return private_key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
        serialization.NoEncryption())


def pub_line(raw_pub: bytes, install: str) -> str:
    return f"{PUB_PREFIX} {_b64(raw_pub)} {install}\n"


def parse_pub(text: str) -> tuple[bytes, str]:
    """(raw 32-byte public key, install) from a public key line."""
    parts = (text or "").split()
    if len(parts) != 3 or parts[0] != PUB_PREFIX:
        raise KeyFileError(f"not a {PUB_PREFIX} public key line")
    raw = _unb64(parts[1])
    if len(raw) != 32:
        raise KeyFileError("an Ed25519 public key is 32 bytes")
    return raw, parts[2]


def write_private(path: Path, private_key: Ed25519PrivateKey) -> Path:
    """Create the key file user-only from the first byte. Never overwrites. A key
    directory that does not exist yet is created user-only too."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise KeyFileError(f"{path} already exists; refusing to overwrite a private key") from exc
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(_b64(raw_private(private_key)) + "\n")
    return path


def load_private(path: Path) -> Ed25519PrivateKey:
    """Load a private key, refusing one that other users can read (on POSIX)."""
    path = Path(path)
    try:
        if os.name == "posix" and path.stat().st_mode & 0o077:
            raise KeyFileError(f"{path} is readable by other users; run: chmod 600 {path}")
        raw = _unb64(path.read_text(encoding="ascii"))
    except OSError as exc:
        raise KeyFileError(f"cannot read private key {path}: {exc.strerror or exc}") from exc
    if len(raw) != 32:
        raise KeyFileError(f"{path} does not hold an Ed25519 private key")
    return Ed25519PrivateKey.from_private_bytes(raw)


def sign(data: bytes, private_key: Ed25519PrivateKey) -> str:
    return _b64(private_key.sign(data))


def verify(data: bytes, sig: object, raw_pub: bytes) -> bool:
    """Does base64 `sig` sign `data` under this public key? Never raises."""
    try:
        Ed25519PublicKey.from_public_bytes(raw_pub).verify(_unb64(str(sig)), data)
        return True
    except (KeyFileError, InvalidSignature, ValueError, TypeError):
        return False
