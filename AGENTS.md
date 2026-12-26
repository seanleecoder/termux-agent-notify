# AGENTS.md: agent-notify

## Tests

`python3 -B -m unittest discover -s tests` needs only Python 3.11+ on Linux (including Termux) or
macOS. It never reaches a real `termux-notification`, `osascript` or agent CLI. An empty
collection is a failure.

- Keep delivery tests on a stub-only PATH. Pin Android fixtures to `AGENT_NOTIFY_BACKEND=termux`
  even on macOS.
- Check Termux:API, real banners and the agent CLIs by hand. Record behaviour seen live in
  [docs/harnesses.md](docs/harnesses.md) with the version it was seen on.
- Before a release, start the `macos` workflow by hand or run the suite on a Mac.

## Rules

- A hook must never fail the agent's turn: every error exits 0, and Antigravity and Cursor always
  get a JSON object on stdout.
- Anything only a delivery needs is imported when delivering: the hook runs on every Antigravity
  model call.
- The installer changes only entries it recognises as its own, and refuses a file it cannot parse.
