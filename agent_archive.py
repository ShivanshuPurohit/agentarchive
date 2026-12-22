#!/usr/bin/python3
"""Durable, incremental archive for local coding-agent history.

Raw harness state is staged with copy-on-write clones, inventoried with
SHA-256 provenance, and stored in encrypted restic snapshots.  SQLite files
are captured with the online backup API.  A small catalog records every path,
change, deletion, session, and health check.  Generated indexes are explicitly
rebuildable; the restic repository and capture manifests are authoritative.

This program intentionally uses only the Python standard library plus restic.
It runs on macOS, where launchd can schedule it, and on Linux.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import pathlib
import sys
from typing import Any, Dict, Optional, Sequence, Tuple

from agentarchive.common import COORDINATE_FORMS, DEFAULT_CONFIG, VERSION

# Lazy re-exports keep CLI startup fast (~28ms on search) while preserving
# complete `import agent_archive as aa; aa.<symbol>` compatibility for callers
# and unit tests via PEP 562 module __getattr__.
_LAZY_MODULES: Dict[str, str] = {
    "base64": "base64",
    "collections": "collections",
    "contextlib": "contextlib",
    "ctypes": "ctypes",
    "dt": "datetime",
    "fcntl": "fcntl",
    "getpass": "getpass",
    "gzip": "gzip",
    "hashlib": "hashlib",
    "plistlib": "plistlib",
    "re": "re",
    "reasoning_index": "reasoning_index",
    "secrets": "secrets",
    "shlex": "shlex",
    "shutil": "shutil",
    "sqlite3": "sqlite3",
    "stat": "stat",
    "subprocess": "subprocess",
    "tempfile": "tempfile",
    "time": "time",
    "uuid": "uuid",
}

_LAZY_ATTRS: Dict[str, Tuple[str, str]] = {
    "transcript_is_excluded": ("privacy_filter", "transcript_is_excluded"),
    "workspace_is_excluded": ("privacy_filter", "workspace_is_excluded"),
    **{
        name: ("agentarchive.common", name)
        for name in (
            "DEFAULT_SOURCE_ROOT", "DEFAULT_STATE", "DURABLE_CAPTURE_STATUSES",
            "GITHUB_ISSUE_RE", "GITHUB_PR_RE", "HOME", "KEYCHAIN_ACCOUNT", "KEYCHAIN_SERVICE",
            "LABEL_CAPTURE", "LABEL_VERIFY", "SUCCESSFUL_CAPTURE_STATUSES", "TRANSCRIPT_SUFFIXES",
            "URL_RE", "UUID_RE", "atomic_write", "capture_id", "compact", "ensure_private_tree",
            "md_cell", "progress", "read_json", "run", "sha256_file", "sha256_text",
            "source_variant", "utc_now", "write_json",
        )
    },
    **{name: ("agentarchive.config", name) for name in ("default_config", "load_config", "state_root")},
    **{
        name: ("agentarchive.catalog", name)
        for name in (
            "backup_catalog_to_stage", "catalog_path", "connect_catalog",
            "connect_catalog_readonly", "latest_success", "make_schema", "record_health",
            "record_item",
        )
    },
    **{
        name: ("agentarchive.storage", name)
        for name in (
            "backup_stage", "clear_sqlite_temp_sidecars", "copy_clone", "device_identity",
            "ensure_keychain_password", "ensure_repository", "exclusive_lock",
            "keychain_has_password", "known_restic_snapshot_ids", "latest_restic_snapshot_id",
            "parse_restic_snapshot", "restic", "restic_env", "restic_repository_check",
            "restic_snapshot_inventory", "snapshot_for_capture",
            "sqlite_backup", "verify_snapshot_sentinel",
        )
    },
    **{
        name: ("agentarchive.staging", name)
        for name in (
            "inventory_stage", "pending_inbox_items", "persist_inventory", "prior_files",
            "remove_captured_inbox", "stage_sources", "write_manifest",
        )
    },
    **{
        name: ("agentarchive.metadata", name)
        for name in ("native_macos_xattrs", "path_xattrs", "write_platform_metadata")
    },
    **{
        name: ("agentarchive.audit", name)
        for name in (
            "archived_file_indexes", "audit_incomplete_stage", "audit_staging",
            "physical_entry_fingerprint", "public_staging_audit", "staging_candidates",
            "summarize_staging_audit", "write_staging_audit",
        )
    },
    **{
        name: ("agentarchive.recovery", name)
        for name in (
            "ensure_orphan_capture_row", "persist_orphan_inventory", "read_saved_orphan_audit",
            "recover_incomplete_stages", "validate_existing_stage_metadata",
            "write_orphan_stage_metadata", "write_saved_orphan_audit",
        )
    },
    **{
        name: ("agentarchive.reports", name)
        for name in (
            "generate_capsule", "index_legacy_documents", "render_start_here", "render_status",
            "source_quick_counts",
        )
    },
    **{
        name: ("agentarchive.capture", name)
        for name in ("backup_archive", "capture", "import_legacy", "verify_archive")
    },
    **{
        name: ("agentarchive.indexing", name)
        for name in (
            "after_cutoff", "extract_event", "index_capture", "indexable_jsonl",
            "insert_references", "parse_timestamp", "path_session_id", "prefix_sha256",
            "purge_excluded_sessions", "text_from_content",
        )
    },
    **{
        name: ("agentarchive.search", name)
        for name in (
            "balanced_search_results", "coverage_warnings", "fts_query_variants",
            "legacy_claude_raw_path", "legacy_codex_raw_path", "normalized_fts_query",
            "search_archive", "terse_search_coordinate",
        )
    },
    "indexed_context": ("agentarchive.context", "indexed_context"),
    **{
        name: ("agentarchive.dedup", name)
        for name in ("apply_cow_dedup", "dedup_priority", "duplicate_report")
    },
    **{
        name: ("agentarchive.install", name)
        for name in ("activate_launchd", "install", "launch_plists", "merge_claude_hook")
    },
    **{
        name: ("agentarchive.schedule", name)
        for name in ("enqueue_hook", "power_eligible", "run_scheduled", "run_verify_scheduled")
    },
    "configure_offsite": ("agentarchive.offsite", "configure_offsite"),
    "pull": ("agentarchive.offsite", "pull"),
}


def __getattr__(name: str) -> Any:
    if name in _LAZY_MODULES:
        value = importlib.import_module(_LAZY_MODULES[name])
        globals()[name] = value
        return value
    if name in _LAZY_ATTRS:
        mod_name, attr_name = _LAZY_ATTRS[name]
        value = getattr(importlib.import_module(mod_name), attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _resolve(name: str) -> Any:
    g = globals()
    if name in g:
        return g[name]
    return __getattr__(name)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-archive", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    install_parser = sub.add_parser("install", help="install code, config, hook, repository, and launchd plists")
    install_parser.add_argument("--activate", action="store_true")
    sub.add_parser("activate", help="activate or reload launchd jobs")
    backup_parser = sub.add_parser(
        "backup",
        help="capture all configured harnesses, verify the repository, and exchange sessions with your other devices",
    )
    backup_parser.add_argument("--reason", default="manual-user-request")
    capture_parser = sub.add_parser("capture", help="capture all configured harnesses now")
    capture_parser.add_argument("--reason", default="manual")
    sub.add_parser("run-scheduled", help="launchd entry point")
    sub.add_parser("run-verify-scheduled", help="battery-aware weekly verification entry point")
    sub.add_parser("hook", help="fast Claude SessionEnd hook entry point")
    verify_parser = sub.add_parser("verify", help="verify catalog, repository, and a real restored sentinel")
    verify_parser.add_argument("--read-data", action="store_true")
    sub.add_parser("status", help="show archive health and coverage")
    compact_parser = sub.add_parser("compact", help="compact redundant indexes and verified inventory copies")
    compact_parser.add_argument("--apply", action="store_true", help="apply the verified compaction; default is preview")
    prune_parser = sub.add_parser(
        "prune",
        help="prune duplicate catalog blocks, intraday snapshots, and orphaned manifests without losing unique history",
    )
    prune_parser.add_argument("--apply", action="store_true", help="apply verified pruning; default is preview")
    prune_parser.add_argument("--keep-last", type=int, default=3, help="keep the newest N snapshots (default 3)")
    prune_parser.add_argument("--keep-daily", type=int, default=7, help="keep 1 snapshot/day for the last N days (default 7)")
    prune_parser.add_argument("--keep-weekly", type=int, default=4, help="keep 1 snapshot/week for the last N weeks (default 4)")
    prune_parser.add_argument("--skip-restic", action="store_true", help="skip restic snapshot retention/pruning")
    prune_parser.add_argument("--skip-catalog", action="store_true", help="skip catalog duplicate block compaction")
    import_parser = sub.add_parser("import-legacy", help="archive both existing analysis workspaces before cleanup")
    import_parser.add_argument("--name", default="legacy-workspaces-pre-dedup")
    search_parser = sub.add_parser("search", help="search historical and incremental evidence")
    reasoning_parser = sub.add_parser(
        "reasoning", help="search readable Claude/Codex reasoning without tool-output noise"
    )
    for query_parser in (search_parser, reasoning_parser):
        query_parser.add_argument("query", nargs="+", help="FTS query; shell quoting is optional")
        query_parser.add_argument("--limit", type=int, default=8, help="hits to print (default 8)")
        query_parser.add_argument("--json", action="store_true", help="full provenance as JSON")
    serve_parser = sub.add_parser(
        "serve", aliases=["browse"], help="open the foreground localhost transcript and reasoning viewer"
    )
    serve_parser.add_argument("--port", type=int, default=0)
    serve_parser.add_argument("--no-open", action="store_true")
    context_parser = sub.add_parser(
        "context", help="expand one search hit ID or incremental PATH:LINE under a character budget"
    )
    context_parser.add_argument("coordinate", help=COORDINATE_FORMS)
    context_parser.add_argument("--before", type=int, default=0, help="neighbouring lines before the target")
    context_parser.add_argument("--after", type=int, default=0, help="neighbouring lines after the target")
    context_parser.add_argument("--max-chars", type=int, default=6000, help="output budget, 256-100000 (default 6000)")
    report_parser = sub.add_parser("dedup-report", help="find exact duplicate workspace files")
    report_parser.add_argument("--minimum-size", type=int, default=1024 * 1024)
    apply_parser = sub.add_parser("dedup-apply", help="replace reported duplicates with safe APFS COW clones")
    apply_parser.add_argument("--report", default="")
    sub.add_parser(
        "staging-audit",
        help="hash abandoned staging trees and prove which contents already exist in durable snapshots",
    )
    cleanup_parser = sub.add_parser(
        "staging-cleanup",
        help="archive, verify, and remove incomplete abandoned staging trees",
    )
    cleanup_parser.add_argument(
        "--apply",
        action="store_true",
        help="perform recovery and deletion; without this flag the command is an audit-only dry run",
    )
    cleanup_parser.add_argument(
        "--read-data",
        action="store_true",
        help="read and verify every repository blob before deleting staging trees",
    )
    offsite_parser = sub.add_parser(
        "configure-offsite", help="connect this device to the folder that all your devices share sessions through",
    )
    offsite_parser.add_argument("repository", help="any restic repository, such as rclone:gdrive:agentarchive")
    offsite_parser.add_argument("--password-command", help="print the password instead of asking for it")
    sub.add_parser("pull", help="fetch and index the sessions your other devices shared; backup does this too")
    restore_parser = sub.add_parser("restore", help="restore a restic snapshot")
    restore_parser.add_argument("snapshot")
    restore_parser.add_argument("target")
    receipts_parser = sub.add_parser(
        "receipts", help="read deleted transcripts' model-call receipts back from the snapshots that still hold them"
    )
    receipts_parser.add_argument("--dry-run", action="store_true", help="count what the snapshots hold, restoring nothing")
    record_parser = sub.add_parser("record", help="add a curated decision/failure/outcome record")
    record_parser.add_argument("--kind", required=True, choices=("decision", "failure", "unresolved", "outcome", "supersession"))
    record_parser.add_argument("--title", required=True)
    record_parser.add_argument("--project")
    record_parser.add_argument("--status")
    record_parser.add_argument("--body")
    record_parser.add_argument("--harness", choices=("claude", "codex", "pi", "muse", "kimi", "antigravity"))
    record_parser.add_argument("--session")
    record_parser.add_argument("--evidence-query")
    record_parser.add_argument("--supersedes")
    args, unknown = parser.parse_known_args(argv)
    if unknown:  # report leftovers against the chosen subcommand, not the whole command list
        sub.choices.get(args.command, parser).error(f"unrecognized arguments: {' '.join(unknown)}")
    config_path = pathlib.Path(args.config).expanduser().resolve()

    if args.command == "install":
        result = _resolve("install")(config_path, activate=args.activate)
    elif args.command == "activate":
        _resolve("activate_launchd")(config=_resolve("load_config")(config_path))
        result = {"activated": True}
    else:
        config = _resolve("load_config")(config_path)
        if args.command == "backup":
            with _resolve("exclusive_lock")(config):
                result = _resolve("backup_archive")(config, args.reason)
        elif args.command == "capture":
            with _resolve("exclusive_lock")(config):
                result = _resolve("capture")(config, args.reason)
        elif args.command == "run-scheduled":
            result = _resolve("run_scheduled")(config)
        elif args.command == "run-verify-scheduled":
            result = _resolve("run_verify_scheduled")(config)
        elif args.command == "hook":
            result = _resolve("enqueue_hook")(config)
        elif args.command == "verify":
            with _resolve("exclusive_lock")(config):
                result = _resolve("verify_archive")(config, args.read_data)
        elif args.command == "status":
            conn = _resolve("connect_catalog")(config)
            try:
                _resolve("render_status")(config, conn)
            finally:
                conn.close()
            print((_resolve("state_root")(config) / "STATUS.md").read_text(encoding="utf-8"))
            return 0
        elif args.command == "import-legacy":
            with _resolve("exclusive_lock")(config):
                result = _resolve("import_legacy")(config, args.name)
        elif args.command == "compact":
            from agentarchive.maintenance import compact_catalog
            with _resolve("exclusive_lock")(config):
                result = compact_catalog(config, args.apply)
        elif args.command == "prune":
            from agentarchive.maintenance import prune_archive
            with _resolve("exclusive_lock")(config):
                result = prune_archive(
                    config,
                    apply=args.apply,
                    keep_last=args.keep_last,
                    keep_daily=args.keep_daily,
                    keep_weekly=args.keep_weekly,
                    skip_restic=args.skip_restic,
                    skip_catalog=args.skip_catalog,
                )
        elif args.command in ("search", "reasoning"):
            for warning in _resolve("coverage_warnings")(config):
                print(f"Archive coverage warning: {warning}", file=sys.stderr)
            found = _resolve("search_archive")(
                config, " ".join(args.query), args.limit, reasoning_only=args.command == "reasoning"
            )
            if args.json:
                print(json.dumps(found, ensure_ascii=False, indent=2))
            else:
                terse_coord = _resolve("terse_search_coordinate")
                for index, item in enumerate(found, 1):
                    coordinate = terse_coord(item)
                    hit = f" {item['hit_id']}" if item.get("hit_id") else ""
                    print(
                        f"{index}. [{item.get('match_mode','?')} "
                        f"{item.get('harness','?')}/{item.get('source','?')}{hit}] "
                        f"{coordinate}: {item.get('excerpt','')}"
                    )
            return 0
        elif args.command in {"serve", "browse"}:
            if not 0 <= args.port <= 65535:
                parser.error("--port must be between 0 and 65535")
            from transcript_viewer import serve
            return serve(config, _resolve("search_archive"), args.port, not args.no_open)
        elif args.command == "context":
            try:
                sys.stdout.write(
                    _resolve("indexed_context")(config, args.coordinate, args.before, args.after, args.max_chars)
                )
            except ValueError as exc:
                print(f"context error: {exc}\ncoordinate forms: {COORDINATE_FORMS}", file=sys.stderr)
                return 2
            return 0
        elif args.command == "dedup-report":
            with _resolve("exclusive_lock")(config):
                destination = _resolve("duplicate_report")(config, args.minimum_size)
            result = _resolve("read_json")(destination)
        elif args.command == "dedup-apply":
            report = pathlib.Path(args.report).expanduser().resolve() if args.report else _resolve("state_root")(config) / "dedup-report.json"
            with _resolve("exclusive_lock")(config):
                result = _resolve("apply_cow_dedup")(config, report)
        elif args.command == "staging-audit":
            with _resolve("exclusive_lock")(config):
                _resolve("ensure_private_tree")(_resolve("state_root")(config))
                conn = _resolve("connect_catalog")(config)
                try:
                    result = _resolve("public_staging_audit")(_resolve("audit_staging")(config, conn))
                finally:
                    conn.close()
        elif args.command == "staging-cleanup":
            with _resolve("exclusive_lock")(config):
                _resolve("ensure_private_tree")(_resolve("state_root")(config))
                conn = _resolve("connect_catalog")(config)
                try:
                    if args.apply:
                        result = _resolve("recover_incomplete_stages")(
                            config,
                            conn,
                            read_data=args.read_data,
                        )
                    else:
                        result = {
                            "dry_run": True,
                            **_resolve("public_staging_audit")(_resolve("audit_staging")(config, conn)),
                        }
                finally:
                    conn.close()
        elif args.command == "configure-offsite":
            result = _resolve("configure_offsite")(
                config_path, args.repository, args.password_command,
            )
        elif args.command == "pull":
            with _resolve("exclusive_lock")(config):
                result = _resolve("pull")(config)
        elif args.command == "restore":
            pathlib.Path(args.target).mkdir(parents=True, exist_ok=True)
            restored = _resolve("restic")(config, ["restore", args.snapshot, "--target", args.target])
            result = {"snapshot": args.snapshot, "target": args.target, "output": restored.stdout}
        elif args.command == "receipts":
            from agentarchive.receipts import backfill
            with _resolve("exclusive_lock")(config):
                conn = _resolve("connect_catalog")(config)
                try:
                    result = backfill(config, conn, dry_run=args.dry_run)
                finally:
                    conn.close()
        elif args.command == "record":
            result = _resolve("record_item")(config, args)
        else:
            parser.error(f"unhandled command: {args.command}")
            return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command in ("backup", "verify") and result.get("status") == "failed":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
