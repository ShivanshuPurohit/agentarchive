# Configuration

`agent-archive install` writes the complete configuration to
`~/Library/Application Support/AgentArchive/config.json`, on Linux
`~/.local/share/AgentArchive/config.json`. Keep that generated file local.
`--config PATH` selects a different complete configuration file.

## Source and storage settings

| Setting | Purpose |
|---|---|
| `state_root` | Private catalog, indexes, manifests, runtime, and operational state. |
| `sources.claude.root`, `sources.codex.root`, `sources.pi.root`, `sources.muse.root`, `sources.kimi.root`, `sources.antigravity.root` | Harness homes; defaults are `~/.claude`, `~/.codex`, `~/.pi/agent`, `~/.local/share/muse`, `~/.kimi-code`, and `~/.gemini` (covering both `antigravity/` app and `antigravity-cli/` `agy`). |
| `sources.HARNESS.paths`, `sources.HARNESS.sqlite` | Retained paths and databases captured through SQLite's backup API. |
| `sources.HARNESS.legacy_cutoff_utc` | Optional cutoff when earlier non-tool content is already covered by a historical index. Empty on new installations. |
| `excluded_workspaces` | Workspace roots left out of capture, search and the viewer, with everything their sessions left in shared app files. |
| `restic_binary` | Executable location, discovered from `PATH` on installation. |
| `local_repository` | Encrypted local recovery repository. |
| `password_command` | Command restic uses to obtain its password. Keep credentials outside the source repository. |
| `restic_host` | Snapshot host identity; defaults to `agentarchive`. |
| `offsite` | The folder all your devices share, written by `configure-offsite`. See [CROSS_DEVICE.md](CROSS_DEVICE.md). |

## Existing installation identities

An existing archive may use custom identifiers. Preserve them in its local
configuration before installing code with different defaults:

```json
{
  "restic_host": "archive-workstation",
  "keychain_service": "org.example.archive.restic",
  "keychain_account": "agentarchive",
  "launchd_labels": {
    "capture": "org.example.archive.capture",
    "verify": "org.example.archive.verify"
  }
}
```

This is a fragment to merge into the generated configuration. Preserve the
existing `password_command`, repository path, sources, and cutoff values.
Changing the Keychain service is not a password migration, and changing a job
label does not remove an older launchd job. `install` and `activate` consume the
configured identities.

## Optional historical indexes

New installations have no historical dependencies. Existing Claude and Codex
evidence databases can be configured through `legacy_indexes`. These adapters
expect AgentArchive's earlier Claude/Codex evidence schemas.

Each entry has `harness`, `name`, `database`, and optionally `start_here`.
Markdown routing documents are indexed from the directory containing
`start_here`. The optional top-level `legacy_comparison` names a comparison
document for the generated entrypoint. `legacy_workspaces` identifies archive
trees used by explicit legacy backup and deduplication commands.

```json
{
  "harness": "claude",
  "name": "Earlier Claude history",
  "database": "~/Archives/claude/analysis/cutoff/claude_index.sqlite",
  "start_here": "~/Archives/claude/analysis/complete/START_HERE.md"
}
```

## Local files and publication

Generated databases, manifests, credentials, recovered metadata, `.local/`,
and working notes are ignored by Git. Keep machine-specific operational notes
there or under the installed state directory. Repository tests include a guard
against accidentally tracking private state and literal personal home paths.
