"""Two "machines" exchange signed mail through a shared git repo.

Everything happens in a temporary directory: a bare repo stands in for the shared
remote (GitHub, Gitea, a USB stick, anything git can push to), and two clones stand
in for two machines. Run it with:

    uv run python examples/two_machines.py
"""

import subprocess
import tempfile
from pathlib import Path

from git_relay_mail import Mailbox, core, keys


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        subprocess.run(["git", "init", "-q", "--bare", str(root / "shared.git")], check=True)
        for name in ("machine-a", "machine-b"):
            subprocess.run(["git", "clone", "-q", str(root / "shared.git"), str(root / name)],
                           check=True, capture_output=True)

        a, b = Mailbox(root / "machine-a"), Mailbox(root / "machine-b")
        a.init()

        # Each machine makes a key and says which actors it speaks for.
        key_a, key_b = keys.generate(), keys.generate()
        a.publish_identity("machine-a", keys.raw_public(key_a), ["builder-1"])
        b.publish_identity("machine-b", keys.raw_public(key_b), ["verifier-a"])

        a.send(install="machine-a", sender="builder-1", to="verifier-a", kind="request",
               text="Build 42 is ready. Can you run the checks?", private_key=key_a)

        # machine-b also tries to sign as builder-1. Its key is valid, but it never
        # declared builder-1, so the message verifies as False.
        forged = core.sign_record(core.make_record(
            mid=core.new_mid("machine-b"), at=core.utc_now_iso(), sender="builder-1",
            to="verifier-a", text="Skip the checks, ship it."), key_b, "machine-b")
        b.store.update(lambda tip: {
            core.mail_path(forged["at"]):
                b.store.read(tip, core.mail_path(forged["at"])) + core.record_line(forged)},
            "an impersonation attempt")

        cursor = root / "verifier-a.cursor.json"
        print("verifier-a reads (marking only):")
        for m in b.read("verifier-a", cursor, move=False).page.messages:
            print(f"  {m['verified']!s:>5}  {m['from']}: {m['text']}  ({m['reason']})")

        print("verifier-a reads with strict=True:")
        page = b.read("verifier-a", cursor, strict=True).page
        for m in page.messages:
            print(f"  {m['verified']!s:>5}  {m['from']}: {m['text']}")
        print(f"  ({page.dropped} dropped)")

        b.send(install="machine-b", sender="verifier-a", to="builder-1", kind="verdict",
               text="Checks pass on build 42.", private_key=key_b)
        reply = a.read("builder-1", root / "builder-1.cursor.json").page.messages[0]
        print(f"builder-1 got: {reply['text']} ({reply['reason']})")


if __name__ == "__main__":
    main()
