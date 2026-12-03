# Real startup screens

Captured on 2026-12-03 from Claude Code 2.1.336 and Codex CLI 0.163.0, using the usage poller's PTY capture in isolated router state. Account identifiers and probe folder paths are scrubbed. ANSI sequences and carriage returns are intentionally preserved: read as bytes, not universal-newline text.

- `claude.ansi`: actual CR-delimited composer (login unavailable in the child context; composer readiness is independent of subscription authentication).
- `codex.ansi`: actual startup composer; no `Model:` field, unlike the old expected startup marker.
- `claude-trust.ansi`: actual trust dialog; absolute-column ANSI movements split the words into separate lines in `_plain`, so trust detection must accept whitespace, not only literal spaces.

The tests replay these screens through a raw-mode fake CLI and assert the exact command received, or no command when a later confirmation dialog/trust prompt blocks input. Terminal capability replies are excluded from command assertions.
