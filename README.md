# AgentArchive

AgentArchive continuously preserves local Claude Code, Codex, pi, Muse, Kimi, and Google Antigravity work without relying on a harness’s retention policy.

## Quick start

AgentArchive runs on macOS and on Linux, including WSL, with Python 3.9 or newer
and `restic` on `PATH`. The Python runtime uses only the standard library and the
local rollout viewer is dependency-free HTML, CSS, and vanilla JavaScript (no
Node.js or frontend build step required). Use `uv` for the development
environment and local package installation.

With Claude Code and Codex initialized on the machine, run:

```bash
uv sync --locked
uv run agent-archive install --activate
uv run agent-archive backup
uv run agent-archive browse
```

On Linux leave out `--activate`, which schedules captures through macOS's launchd.
Run `backup` by hand or from cron there.

Installation creates private configuration under
`~/Library/Application Support/AgentArchive/config.json`, on Linux
`~/.local/share/AgentArchive/config.json`. Edit that file for
source locations, workspace exclusions, historical indexes, or custom service
identities. Fresh installations scan retained history without a date cutoff.
See [CONFIGURATION.md](CONFIGURATION.md) for configuration and upgrade details.

## Local package and development

```bash
uv sync --locked
uv run agent-archive --version
uv run python -m unittest discover -s tests
node --test tests/test_viewer_frontend.mjs
uv build
uv tool install .
```

`uv build` produces a source archive and wheel in `dist/`. Both archives include the
static viewer assets under `agentarchive/web/`. Neither includes local configuration,
transcripts, private working files, or Git history. Nothing is uploaded by these
commands. Package metadata explicitly blocks PyPI uploads for now.

The console command, `python -m agentarchive`, and the existing
`python agent_archive.py` entrypoint use the same implementation. The legacy
`agent_browse.py` utility remains available for migration compatibility.

See [CONTRIBUTING.md](CONTRIBUTING.md) for checks and release preparation.

## Code layout

`agent_archive.py` is the command entrypoint and a compatibility facade for
existing Python consumers. The `agentarchive/` package contains the implementation:

- `indexing.py`, `search.py`, `context.py`: extract, find, and expand evidence.
- `catalog.py`, `reports.py`: schema, health records, capsules, and onboarding.
- `capture.py`, `staging.py`, `storage.py`: capture orchestration, inventories,
  SQLite backups, and restic snapshots.
- `exclusion.py`: taking excluded workspaces out of a staged capture.
- `audit.py`, `recovery.py`, `metadata.py`: preserved-file accounting and verified
  staging recovery, including macOS metadata.
- `install.py`, `schedule.py`, `runtime.py`: installation, scheduled operations,
  and the files an installation runs from.
- `offsite.py`: exchanging sessions with your other devices.
- `maintenance.py`, `dedup.py`: compaction, pruning, and workspace deduplication.
- `common.py`, `config.py`: shared primitives and configuration.

The existing standalone reasoning index, privacy filter, and transcript viewer
remain separate. Tests are grouped by behavior; run them with
`uv run python -m unittest discover -s tests`.

It has four deliberately separate layers:

1. Copy-on-write staging, where the file system supports it, and consistent SQLite backups.
2. Encrypted, chunk-deduplicated restic snapshots containing raw evidence and append-only manifests.
3. A rebuildable SQLite catalog, incremental FTS index, and normalized readable-reasoning index.
4. Deterministic Markdown capsules and a cross-harness `START_HERE.md` for agent onboarding.

The catalog, capsules, and onboarding Markdown are normal plaintext files readable by Claude and Codex under the user's macOS account. Encryption applies only to the restic recovery repositories, not to day-to-day indexing or search.

Authentication files, browser credentials, caches, and temporary runtimes are excluded. Conversation files, externalized tool results, attachments, memories, tasks, custom instructions, useful configuration, and consistent Codex state databases are retained.

Several devices can search each other's sessions through one shared folder, for
example on Google Drive. See [CROSS_DEVICE.md](CROSS_DEVICE.md).

`excluded_workspaces` in `config.json` filters transcripts across all capture
harnesses. Capture checks structured workspace metadata through the final JSONL
record, including a workspace change after an earlier capture. Claude originals,
child transcripts and checkpoints inherit an exclusion for the same session ID.
A session whose recorded working directory is that path or a
descendant is removed from capture staging before indexing or restic backup,
rejected by Claude's checkpoint hook, omitted from exact-session lookup, and
hidden from the live transcript viewer. Adding a root also purges any matching
derived catalog rows and capsules. Live harness files are never changed; their
retention remains the user's decision. Kimi exclusions remove the complete staged
session directory, including subagents, plans, file history, logs, and task output.

What such a session left elsewhere stays out too: its entries in prompt histories,
session lists, app state and app databases, and its copies of edited files, pastes,
to-do lists, plans, attachments and Codex memories. A shared file that cannot be read
to check this is left out with a warning. Three things remain by design: what a public
session itself says about an excluded folder, a summary that Codex wrote from several
sessions at once, and snapshots made before the exclusion was added. In databases over
64 MB, scraps of deleted entries, such as an ID, can survive in half-used pages.
Other programs running as the same OS user can open the original files directly.

Pi transcripts are captured and indexed from `~/.pi/agent/sessions/`, separately
from Codex even when pi uses the `openai-codex` provider. Run `agent-archive install`
after upgrading to add this source to existing installations. Only `sessions/`
is included; credentials and configuration are not. Pi uses the existing capture,
search, reasoning, and `context i:pi:BLOCK_ID` paths; no new viewer or hook is added.

Muse transcripts are captured and indexed from `~/.local/share/muse/sessions/`
(one `session.jsonl` per session under a date shard, plus `subagent/` child
logs), with `tui-history.jsonl`, `skills/`, and a consistent `session-index.db`
backup. Authentication material under `~/.config/muse` is not included. Only
committed conversation records are indexed: prompts, user steers, assistant
messages, tool calls and results, readable reasoning summaries (committed
reasoning ciphertext is never indexed), and model-call usage receipts.
Approval-review logs stay in raw capture without becoming search sessions.
Muse uses the existing capture, search, reasoning, and `context i:muse:BLOCK_ID`
paths; no new viewer or hook is added.

Kimi sessions are captured from `~/.kimi-code/sessions/`. Each main agent and
subagent has an `agents/*/wire.jsonl` transcript; `state.json` supplies the
workspace used for privacy filtering and parent/child metadata links related
rollouts. Current protocol 1.5 and imported protocol 1.0 records are supported.
Indexing uses authoritative prompt, text, thinking, tool-call/result, and
`usage.record` events without duplicating their mirrored copies. Other session
artifacts remain raw-only. Kimi uses the existing capture, search, reasoning,
capsule, and `context i:kimi:BLOCK_ID` paths; no new viewer or hook is added.
Run `agent-archive install` after upgrading to add Kimi to an existing config.

Google Antigravity sessions are captured from both the desktop app
(`~/.gemini/antigravity/`) and the `agy` CLI (`~/.gemini/antigravity-cli/`)
under `sources.antigravity` (`root: ~/.gemini`). Capture retains `brain/`,
`annotations/`, `antigravity-cli/history.jsonl`, and consistent SQLite backups
of `conversation_summaries.db` while excluding OAuth credentials, caches, logs,
and per-conversation binary `conversations/*.db` stores. Only the untruncated
`brain/<id>/.system_generated/logs/transcript_full.jsonl` is indexed (not the
truncated `transcript.jsonl` or `chunks/` mirrors), preserving full Gemini
thought summaries, prompts, replies, tool calls/results, and per-call usage
receipts (`input_tokens` uncached + `cache_read_tokens` cached). Workspace and
parent/subagent lineage come from `conversation_summaries.db`, subagent
descriptors, and `history.jsonl`; excluded workspaces remove the complete
staged brain directory, annotations, subagent descriptors, history entries, and
matching rows/FTS entries from staged `conversation_summaries.db`. Antigravity
uses capture, search, reasoning, capsules, `context i:antigravity:BLOCK_ID`,
and the live transcript viewer (`agent-archive serve`, including full thinking
blocks, tool call/result pairing, uploaded media, and turn analysis). Run
`agent-archive install` after upgrading to add Antigravity to an existing config.

Claude Desktop's "Import Claude Code CLI sessions" rewrites a transcript in place
and keeps the original beside it as `<id>.jsonl.pre-import`. Capture keeps both.
Indexing treats the original as a source variant of the same session: its events,
including the thinking the rewrite removed, are searchable and expandable at their
own raw coordinate, shown as `<session>.pre-import:LINE`, while the session row,
capsule and viewer sidebar follow the canonical `.jsonl`. An event both files hold
is reported once, from the canonical file. The excluded-workspace boundary applies
to both files alike.

## Installed locations

- Program and private state: `~/Library/Application Support/AgentArchive/`, on Linux `~/.local/share/AgentArchive/`
- CLI symlink: `~/.local/bin/agent-archive`
- Daily job, including while on battery: `~/Library/LaunchAgents/org.agentarchive.capture.plist`
- Weekly AC-power-only verification and restore test: `~/Library/LaunchAgents/org.agentarchive.verify.plist`
- Claude `SessionEnd` hook: merged into `~/.claude/settings.json`

The restic password lives in the macOS login Keychain under service
`org.agentarchive.restic-local` by default. Existing installations can retain a
custom service name in private configuration. On Linux it is in
`repository-password` in the state folder, readable only by you. The password is
not stored in this project, either harness home, or the restic repository.

The service does not wake the Mac. Claude's `SessionEnd` hook makes a fast APFS copy-on-write checkpoint of only the just-ended transcript and returns. Consolidation, hashing, SQLite backups, indexing, and restic work run once per day on either AC or battery power, while still deferring in Low Power Mode. The heavier weekly full-repository verification keeps its own AC-power requirement. The launchd jobs run with low CPU priority and low-priority I/O.

## Commands

```bash
agent-archive status
agent-archive backup
agent-archive configure-offsite rclone:gdrive:agentarchive
agent-archive pull
agent-archive capture --reason manual
agent-archive search 'timeout AND retry'
agent-archive search timeout AND retry --limit 20 --json
agent-archive reasoning 'rejected architecture'
agent-archive browse
agent-archive serve
agent-archive serve --port 0 --no-open
agent-archive context 'i:codex:BLOCK_ID' --max-chars 4000
agent-archive context 'r:codex:PAYLOAD_ID' --max-chars 4000
agent-archive context 'l:claude:BLOCK_ID' --max-chars 4000
agent-archive context '/absolute/raw/path.jsonl:LINE' --max-chars 4000
agent-archive record --kind decision --title 'TITLE' --body 'WHY' --evidence-query 'QUERY'
agent-archive verify --read-data
agent-archive dedup-report
agent-archive staging-audit
agent-archive staging-cleanup
```

`agent-archive backup` is the normal manual workflow: it captures all configured harnesses,
writes the encrypted Restic snapshot, checks the catalog and repository,
restores the recorded sentinel, and exchanges sessions with your other devices
once one is connected. Repository checks automatically run Restic's
stale-only `unlock` and retry once after lock exit code 11; active locks remain
locked and make the command fail.

Manual backup validates the consistent catalog snapshot while Restic stores it.
It checks the whole repository during the capture and the new snapshot during
final verification. A capture cannot
become successful before both writing and full catalog validation finish. Its result labels
`verify.catalog_basis` as `checked capture snapshot`; standalone `verify` checks
the current live catalog.

On APFS, the catalog snapshot uses a filesystem clone only after a successful
WAL checkpoint and while holding a SQLite writer lock. A concurrent writer,
busy checkpoint, or unavailable clone selects SQLite's online-backup fallback.
Both paths keep the complete catalog integrity check, repository check, and
restored-sentinel verification. `capture.catalog_snapshot` reports the method,
size, and integrity result; no configured source is omitted to gain speed.

Search is deliberately two-stage and token-bounded. The first command returns
at most eight deduplicated 40-token passages by default. It preserves quoted
phrases and explicit Boolean queries, removes common question words, and tries
whole-word inflections and nearby term groups. Broader retrieval runs only when
the precise candidates do not contain a usable local match. Source diversity
does not override relevance; copied search responses and injected instructions
are demoted. More candidates are fetched before deduplication so repeated
rollouts do not consume the result budget. No embedding service is used.
Proximity groups run separately to avoid SQLite snippet failures when multiple
`NEAR` groups are combined with `OR`; their results are merged before ranking.
Its text view emits stable hit IDs plus compact session coordinates; selected
`context` output and `search --json` retain full absolute provenance. Use
`context` only on a selected hit ID or coordinate; it reads indexed blocks,
defaults to a 6,000-character total budget, and marks truncation. Increase that
budget only after the terse result has been chosen.

Tool-call inputs are indexed alongside their outputs, including Codex freeform
`custom_tool_call.input`, conventional `function_call.arguments`, older flat
Codex records, and Claude `tool_use.input`. The next normal `capture` or `backup`
after upgrading to 1.6.0 revisits previously scanned transcripts once, including
unchanged files, and adds missing calls. Tool calls are checked even before the
historical date cutoff. This uses retained, privacy-filtered source files; it
cannot recreate a transcript absent from those sources.

Model-call receipts are indexed the same way into `usage`: one row per model
call with its model, timestamp and input, cached, cache-written, output and
reasoning token counts, read through the viewer's receipt parser so repeated
Claude content-block lines and mirrored Codex `token_count` events count once
and inherited Codex parent receipts are left out. Only the canonical transcript
feeds it; a kept `.pre-import` original would double its calls. A session
captured under two paths (a hook-inbox copy beside its transcript, a Codex
rollout before and after archiving) repeats its identities under each, so a
reader counts each `(harness, session_id, identity)` once. The per-file
`indexed_files.usage_version` checkpoint backfills previously scanned
transcripts once on the next capture, as the tool-call checkpoint did.

Transcripts scanned before the usage table existed and gone from disk since get
their receipts back with `agent-archive receipts` (`--dry-run` counts first):
for each one the newest version held by a snapshot the repository still has is
restored under the state root, read with the same parser, and stamped. A
transcript whose every version was in a snapshot since forgotten is counted as
unrecoverable and keeps carrying no tokens.

The per-file `indexed_files.tool_calls_version` checkpoint records that backfill.
Existing block IDs and output rows are retained. New evidence and upgrade
checkpoints commit together; a failed index transaction can be retried without
partial checkpoints or duplicate calls. Subsequent captures return to incremental
scanning. Capture results report `indexing.files_backfilled` and
`indexing.tool_calls_added`; calls can be retrieved with the existing `search`
and `context` commands.

SQLite FTS5 is the retrieval backend. Search uses its bounded `rank` query path
and ranks the returned passages across all configured harnesses and historical
indexes. Missing historical indexes produce a coverage warning, not a silent
claim that no evidence exists. Exact session IDs use the catalogs rather than
recursively walking live transcript roots.
Semantic embeddings should be added only if a checked golden-query suite shows
lexical recall failures that exact plus short-synonym queries cannot recover.

Run a source-checked, private query set against the real CLI with
`python3 scripts/evaluate_search.py .local/queries.json --output .local/results.json`.
Each JSON case has `id`, `query`, and `expected_hit_ids` (or
`expected_text_sha256` for byte-identical occurrences, `expected_session_id`, or
`expect_empty`). `--cli`, `--config`, and `--repeat` support comparisons against
a frozen corpus; `--check` requires each known answer in the first five results.
Keep real queries and source coordinates outside the published tree.

New catalogs keep transcript text once: FTS reads from `blocks` instead of
maintaining a second text copy. Captures store file changes in SQLite and retain
the complete, checksummed inventory in each compressed manifest. Recovery
audits use those manifests to prove unchanged files are present even if an
earlier snapshot is no longer retained.

`agent-archive compact` previews a migration for older catalogs.
`agent-archive compact --apply` verifies exact manifest replacements, saves a
temporary consistent rollback catalog, rebuilds the external-content search
index, and reclaims unused pages. Every evidence block ID/hash must survive;
unverified inventory rows remain. It never prunes backup snapshots or rollouts.
An interrupted operation retains `catalog.compact-rollback.sqlite` for inspection
before retrying. A successful run removes that temporary copy and saves its
verification receipt under the archive's `audits/` directory.

`reasoning` searches Claude plaintext `thinking` blocks plus the readable Codex
reasoning surfaces that the ordinary message extractor previously missed:
`reasoning.summary[].summary_text`, plaintext reasoning content, and
`event_msg/agent_reasoning`. Codex `encrypted_content` is never represented as
recovered text; only its presence and byte count are recorded while the raw
encrypted value remains in the authoritative transcript snapshot.

Reasoning is normalized rather than copied into another transcript database.
Each exact text payload is stored and tokenized once, while small occurrence
rows retain every session, source file, raw line, timestamp, and capture
coordinate. Search returns terse, deduplicated hit cards; `context` expands one
selected payload and a bounded list of its raw occurrences. Full chain-of-thought
is not injected into an agent prompt by default because hypotheses are often
repetitive or superseded and must be checked against tool output and final
artifacts.

The experimental `agent_browse.db` is not an archival source. Its useful
reasoning/search/view behavior is now provided without a second content store.
`agent_browse.py` remains for migration compatibility; rebuilding its separate
database requires an explicit duplicate-data acknowledgement flag.

`browse` (also `serve`) starts a foreground, read-only viewer on a random `127.0.0.1` port and
normally opens it in the browser. It never becomes a launchd job and stops on
Ctrl-C. The existing catalogs provide global discovery and evidence search;
the selected transcript is paged directly from its authoritative JSONL, so a
live appended record can appear before the next capture without creating a
second content database. Normal, Thinking, Verbose, and Summary are view
filters over one normalized event stream. Large item bodies load in bounded
chunks, tool calls join to results by file-local call ID, and opaque reasoning
is labeled rather than presented as recovered text.

The viewer renders transcripts in a clean Claude Desktop layout with grouped
collapsible tool cards, collapsed-by-default chain-of-thought summaries (expandable
individually or globally with `T`), unified edit diffs, ANSI terminal output,
retained media previews, related subagent navigation, activity timeline, and
per-turn token analysis. It ships directly as ~105 KB of zero-dependency static
assets under `agentarchive/web/` (no Node/npm build required). When
`/Applications/Claude.app` is installed locally on macOS, the server loads its
UI `.woff2` fonts read-only at runtime without bundling proprietary assets.

The persistent sidebar automatically loads every canonical top-level Claude
and Codex chat, grouped by project; subagent and workflow rollouts are an
explicit opt-in. Session-registry rescans run in the background, so opening or
filtering the sidebar never waits on a multi-second live-root refresh, and they
run at most once every five minutes while the viewer is being used. Claude
`isMeta` injections and Codex lifecycle envelopes appear only in Verbose,
while their raw bytes remain available there and in the authoritative JSONL.

The viewer binds only to numeric localhost, uses a fresh per-launch capability
cookie, accepts no mutations, exposes no arbitrary path route, and renders all
transcript text as untrusted content. `--no-open` prints the one-time bootstrap
URL for manual use. Search freshness remains capture-bounded and is labeled
separately from live raw-transcript freshness.

`dedup-apply` never removes required paths. It verifies exact SHA-256 identity and replaces duplicate workspace files with APFS copy-on-write clones. Both paths continue to work, and later edits diverge safely.

`staging-audit` hashes every file and symlink in an abandoned capture workspace,
records directories and extended-attribute hashes, and compares the result only
against catalog entries whose restic snapshots still exist. The detailed,
compressed audit is retained under `audits/staging/`.

`staging-cleanup` is a dry run unless `--apply` is supplied. Applied cleanup
creates a manifest and recovery sentinel, backs up the complete staging tree,
restores and validates the sentinel, confirms the tree did not change during
backup, and runs `restic check` before an atomic quarantine-and-delete. Use
`staging-cleanup --apply --read-data` for a one-time full read of every
repository blob before deletion. If any step fails, the staging tree remains in
place; a later run resumes from the already-verified recovery snapshot instead
of uploading it again. Recovered file inventories and proof reports stay in the
catalog, `manifests/`, and the recovery snapshot.

## Authority and recovery

Raw restic snapshots and their `manifest.jsonl.gz` files are authoritative. SQLite and Markdown are derived and can be regenerated. Every capture records additions, changes, unchanged files, and tombstones for deletions.

Because restic on macOS does not itself retain every Apple-specific metadata
field, each new snapshot also carries a hash-bound
`meta/platform-metadata.jsonl` sidecar. It records birth times, file flags,
hard-link coordinates, and raw extended-attribute values (base64 plus SHA-256)
for files, symlinks, and directories. Snapshot verification restores and hashes
this sidecar in addition to the ordinary recovery sentinel.

Restore a snapshot into a separate directory:

```bash
agent-archive restore latest /tmp/agentarchive-restore
```

Do not restore directly over live `~/.claude` or `~/.codex` without inspecting the recovered tree first.

The local repository is on the same disk as the originals. The folder your devices
share ([CROSS_DEVICE.md](CROSS_DEVICE.md)) keeps the sessions elsewhere too, but not
settings or databases.
