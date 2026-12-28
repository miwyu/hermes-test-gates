# Changelog

## Pack 0.2.0

Both plugins are pinned to `4aae2025fc4e0b4f91f86f3fd10b0db0f9fce55b`. See [migration and rollback](docs/migration.md).

### mutation-check 0.2.0

- **Breaking:** automatic runs require POSIX process groups and explicit `trusted_roots`. Without a match, the hook skips the check. The scratch copy does not isolate test permissions.
- **Breaking:** only recognized full-suite invocations with a visible pytest summary qualify. A selected test, a help request or an ambiguous command never falls back to a broader suite.
- Generate one mutation at a time, prioritize changed lines and bound the worker process group with a shared 22-second deadline.
- Count pytest exit 1 as killed and exit 0 as survived. Report timeouts, runner errors and unchecked candidates separately.
- Retry incomplete checks. Changes to included tests, helpers or configuration invalidate cached results. Resolve edits against the repository being tested.

### tdd-gate 0.3.0

- Track RED/GREEN by session and Git root. The first nudge and `off` remain session-wide. Ambiguous commands no longer update the strict window.
- Recognize tests added after the first edit. Missing or invalid settings select nudge-only mode; only JSON `true` enables strict mode.

## Pack 0.1.0

Initial pack pinned to `5e90b88` with `tdd-gate` 0.2.3 and `mutation-check` 0.1.0.