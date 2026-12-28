# Upgrading from pack 0.1.0

Target: `tdd-gate` 0.3.0 and `mutation-check` 0.2.0. Use the `v0.2.0` checkout for the updated pack. Check each installed `plugin.yaml` rather than assuming that a checkout, the pack and the running plugins match.

## Before replacing code

1. Stop active work and quit Hermes. Locate the plugin directories for the profile you intend to update. The default is `~/.hermes/plugins/`.
2. Preserve both complete plugin directories, including any `settings.json` and installation metadata, outside the plugin search path. Record which plugins were enabled and how they were installed. Keep local settings private.
3. For manual installs, move the old directories aside before copying clean replacements from the `v0.2.0` checkout. Do not copy into existing plugin directories. For pack-managed installs, move the backed-up originals out of the plugin search path, inspect `hermes plugins pack show ./hermes-pack.yaml` from the `v0.2.0` checkout, then run `hermes plugins pack install ./hermes-pack.yaml`. Avoid `--force`.

## Configure before restarting

Settings below are separate JSON files beside each installed plugin’s `__init__.py`, not keys in the repository’s pack manifest. Merge any existing interpreter or scratch overrides rather than overwriting them.

### mutation-check/settings.json

```json
{
  "enabled": true,
  "trusted_roots": ["/absolute/path/to/trusted-repo"]
}
```

Replace the example with the absolute Git root, not a parent workspace. Use `git rev-parse --show-toplevel` in that repository to identify it. Only add projects whose entire suite may safely run repeatedly with your user permissions, environment and network access. A scratch copy is not a sandbox. Keep `scratch` outside the checkout.

To opt out, set `"enabled": false` or use an empty `trusted_roots` list. The new hook skips checks without explicit trust and on non-POSIX hosts. Existing edits are not replayed after a restart.

### tdd-gate/settings.json

```json
{"stage2": false}
```

Use the JSON boolean `true` only if strict RED gating is intentional. A failing run in one repository no longer opens another repository’s window. Run a direct test command from the correct root; unknown targets do not open or close a window.

## Verify and troubleshoot

Restart Hermes and check the installed versions. In a small trusted test project, edit a production `.py` file through `patch` or `write_file`, then run `pytest -q` from the Git root in the same session. Use a passing suite and a file with a mutation candidate. Look for `[mutation-check]` in the tool result. A `pytest --version` call must not trigger a report.

If no report appears, check the trusted root, POSIX support, the visible pytest summary, interpreter availability and whether the same content was already checked. A failing scratch baseline, unsupported invocation or repository limit can also skip a run. Check `logs/mutation-check.jsonl` under the active Hermes home; early skips need not log an entry.

## Roll back

Quit Hermes. Move the updated directories aside, restore the original directories and settings from your backups, and restore the previous enablement state. **The older mutation-check does not enforce `trusted_roots`.** Keep it disabled if you require that restriction. Restart and verify the restored versions before resuming work.