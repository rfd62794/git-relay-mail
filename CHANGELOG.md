# Changelog

All notable changes to this project are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [0.1.0] - 2026-12-12

### Added

- Signed records on a dedicated git branch: one JSON line per message in
  `mail/<YYYY-MM-DD>.jsonl`, with a sender-minted ULID `mid`, Ed25519 signature over
  canonical JSON covering every field, and optional `kind` and `topic`.
- Identity directory on the branch: `identity/<install>.pub` and
  `identity/<install>.actors`, with actor binding so an install can only sign for the
  actor names it declares, and each actor belongs to one install (a name declared by
  two installs verifies for neither). Optional `--identity-ref` to read identities from another ref.
- Verdicts per message (`True`, `False`, `"unsigned"`) with a reason, and a strict read
  mode that drops forgeries and suspicious unsigned mail.
- Per-reader cursors stored in `.git`, with atomic writes, a `.bak` fallback, skew
  tolerance, bounded pages with a `remaining` count, `--peek` and `ack`.
- Sends via git plumbing that never touch the working tree, retried with backoff on
  lost push races; refusal of recipients no install declares.
- `relay-mail` CLI: `init`, `keygen`, `publish`, `send`, `read`, `ack`, `verify`.
