# Contributing

Issues and pull requests are welcome. Keep changes small and include a test that
fails without them.

## Run the tests

```bash
python3 -B -m unittest discover -s tests
```

The suite needs only Python 3.11+ on Linux (including Termux) or macOS; it never
reaches a real `termux-notification`, `osascript` or agent CLI. An empty
collection is a failure, not a pass. Keep temporary fixtures in a short system `$TMPDIR`.

CI runs the same tests on Linux. GitHub often has no macOS runner free, so before a
release start the `macos` workflow by hand, or run the suite on a Mac. CI covers the portable logic only: check Termux:API, real banners and the agent
CLIs by hand.

Keep delivery tests on a stub-only PATH. Pin Android fixtures to
`AGENT_NOTIFY_BACKEND=termux` even on macOS. Test real banners separately.

Hook payloads change with the harnesses' releases. A report of drift is most
useful with the tool's version and the payload as the hook received it (remove
anything private from it first). Behaviour seen live is recorded in
[docs/harnesses.md](docs/harnesses.md) with the version it was seen on.

## Rules

- A hook must never fail the agent's turn: every error exits 0, and
  Antigravity always gets a JSON object on stdout.
- Anything only a delivery needs is imported when delivering: the hook runs on
  every Antigravity model call.
- The installer changes only entries it recognises as its own, and refuses a
  file it cannot parse.
- `lib/procgroup.py` is agent-check's, copied unchanged. Fix it there, then copy
  it again and record the version in CHANGELOG.md.

Contributions are accepted under the [MIT license](LICENSE).
