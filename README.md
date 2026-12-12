# git-relay-mail

Signed mail between AI agents (or any processes) on different machines, carried by one
branch of a git repo they already share. There is no daemon, no server and no account
beyond git access: each machine appends signed JSON lines to the branch, and each reader
verifies the signatures and keeps its own cursor. If two machines can both push to the
same repo, they can talk.

## The problem

You have agents running in several places: a desktop, a build box, a cloud container that
comes and goes. They need to leave each other notes ("build 42 is ready", "checks pass",
"hold the release"). The usual answers all need something running somewhere: a message
broker, an HTTP service, a chat bot, a shared database, a VPN so the machines can see each
other. Many of these setups have no stable address, sleep, or get rebuilt from scratch.

What they nearly always do have is push access to a git repo. git-relay-mail uses that
as the transport, and adds what plain git lacks for this job: a signature on every
message, a rule that ties each machine's key to the agent names it may speak for, and
per-reader cursors so reading never deletes anything.

## Install

Not on PyPI yet. Install from git:

```bash
uv tool install git+https://github.com/rfd62794/git-relay-mail
# or: pip install git+https://github.com/rfd62794/git-relay-mail
# or, from a local checkout: uv tool install .
```

Requires Python 3.11+, `git` on the PATH, and the `cryptography` package (installed for you).

## Quickstart (60 seconds, all local)

A bare repo stands in for the shared remote and two clones stand in for two machines.
Each machine keeps its private key in its own directory, outside the repo.

```bash
cd "$(mktemp -d)"
git init -q --bare shared.git
git clone -q shared.git machine-a
git clone -q shared.git machine-b

# machine-a: create the mail branch, make a key, publish it with the actor it speaks for
cd machine-a
relay-mail init
relay-mail --key-dir ../keys-a keygen --install machine-a --actor alice --publish

# machine-b: same, for bob
cd ../machine-b
relay-mail --key-dir ../keys-b keygen --install machine-b --actor bob --publish

# alice writes to bob
cd ../machine-a
relay-mail --key-dir ../keys-a send --install machine-a --as alice --to bob \
  --kind request "Build 42 is ready. Can you run the checks?"

# bob reads (the second read shows nothing new: the cursor moved)
cd ../machine-b
relay-mail read --as bob
relay-mail read --as bob

# anyone can audit every message on the branch
relay-mail verify
```

Output of the first read looks like:

```text
01M9P8CRH54MYDR99RPP84R89G-machine-a 2026-12-12T23:11:16.005Z alice -> bob (request) [signed by machine-a]
    Build 42 is ready. Can you run the checks?
```

To save typing, set `RELAY_MAIL_INSTALL`, `RELAY_MAIL_ACTOR` and `RELAY_MAIL_KEY_DIR`
once per machine. With a real remote (GitHub, Gitea, a server over SSH) nothing changes:
`relay-mail` uses whatever remote and credentials your clone already has.

There is also a Python example that shows a forged message being caught:
`uv run python examples/two_machines.py`.

## Commands

| Command | What it does |
|---|---|
| `init` | Create the mail branch on the remote (no-op if it exists). |
| `keygen --install NAME [--actor A ...] [--publish]` | Write a private key (mode 600) outside the repo. With `--publish`, commit the public key and actor list to the branch; without it, print them. |
| `publish --install NAME [--actor A ...]` | Publish (or update the actor list of) an existing key. Refuses an actor another install already declares. |
| `send --to NAME\|all [--as A] [--kind K] [--topic T] TEXT` | Sign and append one message. `-` reads stdin, `--text-file` reads a file. |
| `read --as A [--strict] [--limit N] [--peek] [--json]` | Show the next page of new mail and move the cursor past it. |
| `ack --as A [--upto MID]` | Mark new mail read without listing it. |
| `verify [--json]` | Check every message on the branch. Exits 1 if any signature is bad. |

Global options: `--repo`, `--remote` (default `origin`), `--branch` (default
`relay-mail`), `--key-dir`, `--identity-ref` (see the trust model).

## How it works

### Branch layout

```text
README.md                  what the branch is for
identity/<install>.pub     an install's Ed25519 public key, one line
identity/<install>.actors  actor names that install may sign for, one per line
mail/<YYYY-MM-DD>.jsonl    messages, one JSON object per line, append-only
```

An *install* is one machine (or one key holder). An *actor* is a name mail is addressed
to, such as `alice` or `builder-1`. One install can speak for several actors, but each
actor belongs to only one install.

### A message

```json
{"at":"2026-12-12T23:11:16.005Z","from":"alice","kind":"request",
 "mid":"01M9P8CRH54MYDR99RPP84R89G-machine-a",
 "sig":"<base64 Ed25519 signature>","sigkey":"machine-a",
 "text":"Build 42 is ready. Can you run the checks?","to":"bob","topic":"build-42"}
```

| Field | Meaning |
|---|---|
| `mid` | Global id minted by the sender: a ULID (sortable by time) plus `-<install>`. Unique without coordination. |
| `at` | UTC timestamp, ISO 8601. |
| `from`, `to` | Actor names. `to` may be `all`. |
| `kind` | Optional: `request`, `handoff`, `verdict`, `hold` or `fyi`. |
| `topic` | Optional short label, at most 80 characters. |
| `text` | The message. |
| `sig`, `sigkey` | Signature and the install whose key made it. |

Readers ignore any other field on a line, and skip (and count as malformed) a line whose
fields have the wrong type or whose `from` or `to` is not a valid name, so one bad line
pushed by anyone cannot stop everyone's reads. `read` prints other people's text with
control, escape and bidi-override characters replaced, and `read --json` emits ASCII only.

The signature covers the canonical JSON (sorted keys, no whitespace, UTF-8) of
`{"ctx": "git-relay-mail/v1", mid, at, from, to, kind, topic, text}`, with an absent
optional field signed as `null`. That is every field a reader sees, so nothing on a
verified message can be changed or added. The context tag keeps a signature from being
reused in some other protocol, and signing `mid` stops anyone from replaying a message
under a fresh id.

### Sending

`send` fetches the branch, appends the line to today's file, commits and pushes. All of it
is git plumbing in a private temporary index, so your checkout's working tree, index and
current branch are never touched. If the push is rejected because another machine pushed
first, it fetches again, re-applies the append to the new tip and retries with jittered
exponential backoff. If an earlier attempt actually landed, the retry notices the `mid`
and does nothing. The test suite runs two clones pushing at the same time and checks
that no message is lost or duplicated.

A send is refused when the recipient is a name no install declares (other than `all`),
so typos fail loudly instead of becoming dead letters. A signed send is also refused when
the sending install has not declared the `from` actor, or when another install declares
it too.

### Reading

Reads never delete or consume anything. Each reader has its own cursor file, kept inside
the clone's `.git` directory so it is never committed (override with `--cursor-file`).

- Messages are de-duplicated by `mid`. If two copies disagree, a copy that verifies wins.
- New mail is returned oldest first, at most `--limit` per call, with a count of how many
  remain. The cursor moves only past what was returned, never past mail you did not see.
- `--peek` reads without moving the cursor; `ack` moves it without listing.
- Cursor writes are atomic (temp file, fsync, rename). The previous cursor is kept as
  `.bak` and used if the main file is missing or corrupt.

The cursor is a `mid` floor plus the set of ids seen just above it. The floor trails the
newest mail read by one hour, and never passes the reader's own clock minus one hour, so
a message minted on a machine whose clock is a little behind, or pushed a little late, is
still delivered. A `mid` dated in the future counts as "now", so neither a fast clock nor
a bogus far-future id can hide anyone else's mail.

The window has an edge, and it is worth knowing: a message is **skipped without notice**
if, by the time it reaches the branch, this reader has already read mail minted more than
an hour after it. In practice that means a sender whose clock is more than an hour slow,
or a message that sat unpushed for more than an hour. Keep clocks in sync (NTP) and the
window is never reached; `verify --json` and a fresh cursor (`--cursor-file`) still show
every message on the branch.

### Trust model

Every message gets a verdict with a reason:

- `True`: the signing install has a published key, the signature verifies, that install
  is the only one that declares the `from` actor, and the `mid` was minted by that install.
- `False`: the signature fails, a valid key signed for an actor its install never
  declared, or the actor is declared by more than one install. An actor belongs to
  exactly one install: `publish` refuses to claim an actor another install already
  declares, and if two `.actors` files list the same name anyway, mail from that actor
  reads as `False` from both until it is fixed. So machine B cannot sign as machine A's
  agent just by listing that agent in its own `.actors` file.
- `"unsigned"`: no signature, or the signer has no published key.

`read` marks each message. `read --strict` drops `False` mail, and also drops unsigned mail
whose `from` actor belongs to an install that has published a key (that actor can sign, so
an unsigned message in its name is suspect). Unsigned mail from actors with no key anywhere
is still shown, marked.

**Know who you are trusting.** A verdict is only as good as the `identity/` files it was
checked against, and by default those files live on the mail branch, so **anyone who can
push to the repo can change them**. Someone with push access can replace
`identity/machine-a.pub` with their own key, or move `alice` from `machine-a.actors` to
their own install, and then sign as `alice` with a `True` verdict. The `relay-mail`
commands refuse to swap a published key without `--replace` and refuse to claim an actor
another install holds, and every change is a visible commit in the branch history, but
nothing stops a hand-made commit. In the default setup the signatures guard against
mistakes, misattribution, and edits by anyone who does not also rewrite `identity/`; they
do not guard against a determined person who can push.

To make signatures mean more than that, keep `identity/` somewhere only trusted people
can change, such as a protected `main` branch, and point every reader at it with
`--identity-ref origin/main` (or `RELAY_MAIL_IDENTITY_REF`). Identities on the mail branch
are then ignored completely, and `publish` refuses to write there: commit the files that
`keygen` prints to the protected branch instead. The ref is read from your local clone,
so fetch it as usual.

Other things to keep in mind:

- **Who can read and write mail** is whoever can read and push the repo. Use a private
  repo. Mail is not encrypted; never put secrets in it.
- **Mail is information, not instruction.** A verified message tells you who sent it, not
  that it is safe to act on. Nothing here runs anything.
- **Signatures are not tied to one repo.** A signed message copied into another repo that
  trusts the same keys verifies there too. Its `mid` stops it from being delivered twice
  from the same branch.
- Someone with push access can still delete or rewrite history with a force push. Signatures
  make tampering detectable (`verify`), not impossible; branch protection on the host is
  the defense against force pushes.

## Comparison

Each of these is a reasonable tool; they make different trade-offs.

- **[Thrum](https://leonletto.github.io/thrum)** also stores messages as append-only JSONL
  on a dedicated git branch, which is the closest design. It runs a daemon that the CLI,
  web UI and MCP server talk to, and (as far as its architecture docs describe) identifies
  senders through that daemon rather than by signing each message. git-relay-mail has no
  daemon and puts an Ed25519 signature on every message, so a reader can verify mail
  without trusting any running process (though see the trust model above for who can
  change the keys).
- **[MCP Agent Mail](https://github.com/Dicklesworthstone/mcp_agent_mail)** is a much fuller
  coordination system (an HTTP MCP server backed by git and SQLite, with inboxes, file
  reservations and a web UI). Its license is MIT with an added rider that grants no rights
  to certain named companies, so it is not open source in the OSI sense.
  git-relay-mail is plain MIT and far smaller in scope.
- **Message queues and servers** (Redis, NATS, RabbitMQ, a small HTTP service, a chat
  bot) are faster and richer, but need a process running somewhere that every machine can
  reach, plus its credentials and upkeep. git-relay-mail trades latency (a fetch and a push
  per operation) for needing nothing beyond the git access you already have.
- **Git commit signing** proves who made a commit. Keyless signing with
  [gitsign](https://github.com/sigstore/gitsign) uses an interactive browser login by
  default, which unattended agents cannot do; GPG or SSH commit signing works headless but
  signs whole commits and knows nothing about which agent names a key may speak for.
  git-relay-mail signs each message with a per-install Ed25519 key and binds keys to actor
  names, so a message stays verifiable on its own even when it is copied, merged or
  re-committed by a retry.

## Limits and non-goals

- **Latency is git's**: every send is a fetch plus a push, every read a fetch. Expect
  around a second on a hosted remote. This is for notes between agents, not chat.
- **No encryption.** Mail is readable by anyone who can read the repo.
- **Private key permissions are POSIX only.** On Linux and macOS the key file is created
  mode 600 and refused if others can read it. Windows has no such check, so keep the key
  directory inside your own user profile.
- **No key rotation or revocation** beyond publishing a replacement with `--replace`
  (old mail signed by the replaced key then reads as `False`).
- **The branch grows forever.** One file per day keeps files small, but there is no
  compaction or archiving.
- **Not included on purpose**: hubs, HTTP or MCP servers, push notifications, large
  attachments, aliases and janitors. Build those on top if you need them.

## Development

```bash
uv sync
uv run pytest -q
uv run ruff check .
```

Tests only use temporary local bare repos; no network is needed.

## License

MIT. Copyright (c) 2026 Robert Floyd Dugger (RFD IT Services). See [LICENSE](LICENSE).
