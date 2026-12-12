"""The `relay-mail` command line."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__, core, keys
from .core import MailError
from .gitstore import GitError
from .mailbox import Mailbox


def default_key_dir() -> Path:
    if os.environ.get("RELAY_MAIL_KEY_DIR"):
        return Path(os.environ["RELAY_MAIL_KEY_DIR"]).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "relay-mail" / "keys"


def _clean(text: str, keep: str = "\n\t") -> str:
    """Make other people's text safe for a terminal: no escape sequences, control or
    bidi-override characters. Only the characters in `keep` pass through."""
    return "".join(c if c in keep or c.isprintable() else "\N{REPLACEMENT CHARACTER}"
                   for c in str(text))


def render(m: dict) -> str:
    v = m.get("verified")
    if v is True:
        mark = f"[{m['reason']}]"
    elif v is False:
        mark = f"[BAD SIGNATURE: {m['reason']}]"
    else:
        mark = f"[unsigned: {m['reason']}]"
    kind = f" ({m['kind']})" if m.get("kind") else ""
    topic = f" [topic, unsigned: {m['topic']}]" if m.get("topic") else ""
    head = f"{m['mid']} {m['at']} {m['from']} -> {m['to']}{kind}{topic} {mark}"
    # The header is one line: a newline in it could fake a second header with its own mark.
    return _clean(head, keep="") + "\n    " + _clean(m["text"]).replace("\n", "\n    ")


def _mailbox(args) -> Mailbox:
    return Mailbox(args.repo, branch=args.branch, remote=args.remote,
                   identity_ref=args.identity_ref)


def _need(value: str | None, flag: str, env: str) -> str:
    if not value:
        raise MailError(f"{flag} is required (or set {env})")
    return value


def _key_path(args, install: str) -> Path:
    return Path(args.key_dir or default_key_dir()) / f"{install}.key"


def _check_outside_repo(path: Path, repo: str) -> None:
    top = Mailbox(repo).store.git("rev-parse", "--show-toplevel").stdout.strip()
    if top and path.resolve().is_relative_to(Path(top).resolve()):
        raise MailError(f"refusing to write a private key inside the repository ({path})")


# ---- commands ------------------------------------------------------------------------------

def cmd_init(args) -> int:
    created = _mailbox(args).init()
    print(f"created branch {args.branch} on {args.remote}" if created
          else f"branch {args.branch} already exists on {args.remote}")
    return 0


def cmd_keygen(args) -> int:
    install = core.check_name(args.install, "install")
    path = _key_path(args, install)
    _check_outside_repo(path, args.repo)
    private = keys.generate()
    keys.write_private(path, private)
    print(f"private key written to {path} (mode 600, keep it off git)")
    actors = args.actor or [install]
    if args.publish:
        _mailbox(args).publish_identity(install, keys.raw_public(private), actors,
                                        replace=args.replace)
        print(f"published identity/{install}.pub and identity/{install}.actors "
              f"({', '.join(sorted(set(actors)))}) on {args.branch}")
    else:
        print(f"\n# identity/{install}.pub\n{keys.pub_line(keys.raw_public(private), install)}")
        print(f"# identity/{install}.actors\n" + "\n".join(sorted(set(actors))))
        print(f"\nPublish both with: relay-mail publish --install {install} "
              + " ".join(f"--actor {a}" for a in sorted(set(actors))))
    return 0


def cmd_publish(args) -> int:
    install = core.check_name(args.install, "install")
    private = keys.load_private(_key_path(args, install))
    actors = args.actor or [install]
    changed = _mailbox(args).publish_identity(install, keys.raw_public(private), actors,
                                              replace=args.replace)
    print(f"published identity for {install}" if changed else "identity already up to date")
    return 0


def _read_text(args) -> str:
    if args.text_file:
        text = Path(args.text_file).read_text(encoding="utf-8").rstrip("\n")
    elif args.text == "-":
        text = sys.stdin.read().rstrip("\n")
    elif args.text is not None:
        text = args.text
    else:
        raise MailError("give the message text, '-' for stdin, or --text-file")
    return text


def cmd_send(args) -> int:
    install = _need(args.install, "--install", "RELAY_MAIL_INSTALL")
    sender = args.actor or install
    private = None if args.unsigned else keys.load_private(_key_path(args, install))
    rec = _mailbox(args).send(install=install, sender=sender, to=args.to,
                              text=_read_text(args), private_key=private, kind=args.kind,
                              topic=args.topic)
    print(f"sent {rec['mid']} {sender} -> {args.to}" + ("" if private else " (unsigned)"))
    return 0


def _cursor(mb: Mailbox, args, reader: str) -> Path:
    return Path(args.cursor_file) if args.cursor_file else mb.default_cursor_path(reader)


def cmd_read(args) -> int:
    reader = _need(args.actor, "--as", "RELAY_MAIL_ACTOR")
    mb = _mailbox(args)
    res = mb.read(reader, _cursor(mb, args, reader), strict=args.strict, limit=args.limit,
                  move=not args.peek)
    page = res.page
    if args.json:
        print(json.dumps({"messages": page.messages, "remaining": page.remaining,
                          "dropped": page.dropped, "cursor_state": res.cursor_state,
                          "malformed": res.malformed}, indent=2))  # ASCII: no raw escapes
        return 0
    if res.cursor_state in ("recovered", "corrupt"):
        print(f"note: cursor file was {res.cursor_state}", file=sys.stderr)
    for m in page.messages:
        print(render(m))
    if not page.messages:
        print("no new mail")
    if page.dropped:
        print(f"({page.dropped} message(s) dropped by --strict)")
    if page.remaining:
        print(f"({page.remaining} more new message(s); run read again)")
    return 0


def cmd_ack(args) -> int:
    reader = _need(args.actor, "--as", "RELAY_MAIL_ACTOR")
    mb = _mailbox(args)
    n = mb.ack(reader, _cursor(mb, args, reader), upto=args.upto)
    print(f"marked {n} message(s) read")
    return 0


def cmd_verify(args) -> int:
    report = _mailbox(args).verify_all()
    if args.json:
        print(json.dumps({
            "checks": [{"path": c.path, "mid": c.record["mid"], "from": c.record["from"],
                        "verified": c.verdict.ok, "reason": c.verdict.reason,
                        "duplicate": c.duplicate} for c in report.checks],
            "malformed": report.malformed}, indent=2))
    else:
        counts = {"signed": 0, "bad": 0, "unsigned": 0}
        for c in report.checks:
            key = {True: "signed", False: "bad"}.get(c.verdict.ok, "unsigned")
            counts[key] += 1
            if c.verdict.ok is not True or c.duplicate:
                dup = " (repeated mid)" if c.duplicate else ""
                print(_clean(f"{c.path} {c.record['mid']} {c.record['from']}: "
                             f"{c.verdict.ok} - {c.verdict.reason}{dup}", keep=""))
        for path, n in report.malformed.items():
            print(_clean(f"{path}: {n} malformed line(s)", keep=""))
        print(f"{len(report.checks)} message(s): {counts['signed']} signed, "
              f"{counts['bad']} bad, {counts['unsigned']} unsigned")
    return 1 if report.bad else 0


# ---- parser --------------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    env = os.environ.get
    p = argparse.ArgumentParser(prog="relay-mail", description=__doc__)
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--repo", default=".", help="path to a clone of the shared repo")
    p.add_argument("--remote", default=env("RELAY_MAIL_REMOTE", "origin"))
    p.add_argument("--branch", default=env("RELAY_MAIL_BRANCH", "relay-mail"))
    p.add_argument("--identity-ref", default=env("RELAY_MAIL_IDENTITY_REF"),
                   help="read identity/ from this local ref instead of the mail branch")
    p.add_argument("--key-dir", default=None, help="private key directory "
                   "(default $RELAY_MAIL_KEY_DIR or ~/.config/relay-mail/keys)")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the mail branch").set_defaults(func=cmd_init)

    for name, func, helptext in (("keygen", cmd_keygen, "make a signing key for an install"),
                                 ("publish", cmd_publish, "publish an install's identity")):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("--install", required=True)
        s.add_argument("--actor", action="append",
                       help="actor this install may sign for (repeatable; default: install)")
        s.add_argument("--replace", action="store_true",
                       help="allow replacing a different published key")
        if name == "keygen":
            s.add_argument("--publish", action="store_true",
                           help="also commit the public key and actors to the mail branch")
        s.set_defaults(func=func)

    s = sub.add_parser("send", help="sign and send one message")
    s.add_argument("text", nargs="?", help="message text, or '-' to read stdin")
    s.add_argument("--to", required=True, help="actor name, or 'all'")
    s.add_argument("--as", dest="actor", default=env("RELAY_MAIL_ACTOR"))
    s.add_argument("--install", default=env("RELAY_MAIL_INSTALL"))
    s.add_argument("--kind", choices=sorted(core.KINDS))
    s.add_argument("--topic", help="short unsigned label")
    s.add_argument("--text-file")
    s.add_argument("--unsigned", action="store_true", help="send without signing")
    s.set_defaults(func=cmd_send)

    for name, func in (("read", cmd_read), ("ack", cmd_ack)):
        s = sub.add_parser(name, help="read new mail" if name == "read"
                           else "mark new mail read without listing it")
        s.add_argument("--as", dest="actor", default=env("RELAY_MAIL_ACTOR"))
        s.add_argument("--cursor-file")
        if name == "read":
            s.add_argument("--strict", action="store_true",
                           help="drop bad signatures and suspicious unsigned mail")
            s.add_argument("--limit", type=int, default=50)
            s.add_argument("--peek", action="store_true", help="do not move the cursor")
            s.add_argument("--json", action="store_true")
        else:
            s.add_argument("--upto", help="only mail with a mid at or below this one")
        s.set_defaults(func=func)

    s = sub.add_parser("verify", help="check the signature of every message")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_verify)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (MailError, GitError, keys.KeyFileError, OSError) as exc:
        print(f"relay-mail: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
