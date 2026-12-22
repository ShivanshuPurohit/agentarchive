"""Capture and verification workflows consumed by the archive CLI."""

from __future__ import annotations

import contextlib
import concurrent.futures
import datetime as dt
import json
import os
import pathlib
import reasoning_index
import shutil
from typing import Any, Dict, List, Optional, Tuple

from . import catalog, common as utils, config as configuration, indexing, metadata, offsite, reports, staging, storage
from .common import SUCCESSFUL_CAPTURE_STATUSES


def write_snapshot(
    config: Dict[str, Any], stage: pathlib.Path, current_capture: str, repository: concurrent.futures.Future,
) -> Tuple[str, Dict[str, Any]]:
    """Export and validate the authoritative catalog, then write the recovery snapshot.

    It runs beside indexing: the snapshot holds the raw files and authoritative
    tables, never the search index that is rebuilt from them.
    """
    with contextlib.closing(catalog.connect_catalog_readonly(config)) as conn:
        evidence = catalog.backup_catalog_to_stage(conn, stage, validate=True)
        catalog.validate_live_metadata(conn)
    evidence["live_metadata_check"] = "ok"
    utils.progress("capture: catalog validated; writing the local recovery snapshot")
    snapshots = repository.result()
    parent = None if snapshots is None else storage.select_latest_capture_snapshot(snapshots)
    snapshot = storage.backup_stage(config, stage, current_capture, parent=parent)
    utils.progress("capture: local recovery snapshot written")
    return snapshot, evidence


def capture(
    config: Dict[str, Any],
    reason: str,
    refresh_legacy_documents: bool = True,
    *,
    check_repository: bool = True,
    shared: Optional[concurrent.futures.Future] = None,
) -> Dict[str, Any]:
    """Preserve and index the live sources, and upload new sessions when a shared folder is connected.

    `shared` is that folder's snapshot list, if the caller already asked for it.
    """
    state = configuration.state_root(config)
    utils.progress("capture: preparing current live sources (prior staging trees are not scanned)")
    utils.ensure_private_tree(state)
    bg_pool = concurrent.futures.ThreadPoolExecutor(max_workers=6)
    repo_future = bg_pool.submit(storage.ensure_repository, config)
    background = [repo_future]
    if shared is None and offsite.enabled(config):
        shared = bg_pool.submit(offsite.snapshots, config)
    conn = catalog.connect_catalog(config)
    current_capture = utils.capture_id()
    stage = state / "staging" / current_capture
    mirror = state / "mirror"
    if mirror.is_dir():
        # The last capture's copy of the sources: staging only brings it up to date.
        os.replace(mirror, stage)
        shutil.rmtree(stage / "meta", ignore_errors=True)
    else:
        stage.mkdir(parents=True, exist_ok=False, mode=0o700)
    inbox_items = staging.pending_inbox_items(config)
    started = utils.utc_now()
    conn.execute(
        "INSERT INTO captures(capture_id,started_utc,reason,status) VALUES(?,?,?,'capturing')",
        (current_capture, started, reason),
    )
    conn.commit()
    preserved = False
    try:
        excluded_files = set()
        stage_entries = []
        warnings = staging.stage_sources(
            config, stage, excluded_files, conn=conn, stage_entries=stage_entries,
        )
        # Start platform-metadata.jsonl immediately after staging so it overlaps
        # with inventory hashing, inventory persistence, and incremental indexing.
        (stage / "meta").mkdir(parents=True, exist_ok=True, mode=0o700)
        platform_future = bg_pool.submit(
            metadata.write_platform_metadata, stage, entries=stage_entries,
        )
        background.append(platform_future)
        uploaded = None
        if shared is not None:
            uploaded = bg_pool.submit(lambda: offsite.push(config, stage, current_capture, shared.result()))
            background.append(uploaded)
        purged_sessions = indexing.purge_excluded_sessions(config, conn, excluded_files)
        utils.progress("capture: APFS staging complete; inventorying changed files")
        if purged_sessions:
            warnings.append(f"Purged excluded sessions from derived indexes: {purged_sessions}")
        prior_stages = sorted(
            path.name
            for path in (state / "staging").iterdir()
            if path.is_dir() and path != stage
        )
        if prior_stages:
            warnings.append(
                f"Retained {len(prior_stages)} prior staging trees for explicit "
                f"staging-cleanup; normal capture did not scan them"
            )
        rows, counters = staging.inventory_stage(
            conn, stage, current_capture, stage_entries=stage_entries,
        )
        # Overlap manifest.jsonl.gz writing + metadata join with persistence and indexing.
        manifest_warnings = list(warnings)
        manifest_future = bg_pool.submit(
            staging.write_manifest,
            config, stage, current_capture, reason, rows, counters, manifest_warnings,
            stage_entries=stage_entries,
            platform_metadata_future=platform_future,
        )
        background.append(manifest_future)
        staging.persist_inventory(conn, current_capture, rows)
        manifest, manifest_digest = manifest_future.result()
        warnings[:] = manifest_warnings
        conn.execute(
            """
            UPDATE captures SET file_count=?,logical_bytes=?,new_files=?,changed_files=?,
                unchanged_files=?,deleted_files=?,manifest_sha256=?,warnings_json=?
            WHERE capture_id=?
            """,
            (
                counters.get("files", 0),
                counters.get("bytes", 0),
                counters.get("new", 0),
                counters.get("changed", 0),
                counters.get("unchanged", 0),
                counters.get("deleted", 0),
                manifest_digest,
                json.dumps(warnings),
                current_capture,
            ),
        )
        conn.commit()
        snapshot_future = bg_pool.submit(write_snapshot, config, stage, current_capture, repo_future)
        background.append(snapshot_future)
        utils.progress("capture: indexing new records and backfilling tool calls from older extractors")
        index_counts = indexing.index_capture(
            config, conn, stage, current_capture, rows, stage_entries=stage_entries,
        )
        utils.progress(
            f"capture: indexed {index_counts['tool_calls_added']:,} new tool calls; "
            f"backfilled {index_counts['files_backfilled']:,} previously scanned files"
        )
        reasoning_counts = reasoning_index.index_stage(
            conn, stage, current_capture, stage_entries=stage_entries,
        )
        if refresh_legacy_documents:
            reports.index_legacy_documents(config, conn)
        conn.commit()
        indexing.merge_fulltext(conn)
        utils.progress("capture: incremental indexes complete; waiting for the recovery snapshot")
        local_snapshot, catalog_snapshot = snapshot_future.result()
        initial_snapshots = repo_future.result()
        known_count = (len(initial_snapshots) + 1) if initial_snapshots is not None else None
        offsite_snapshot = None
        status = "complete"
        conn.execute(
            "UPDATE captures SET finished_utc=?,status=?,restic_snapshot=?,warnings_json=? WHERE capture_id=?",
            (utils.utc_now(), status, local_snapshot, json.dumps(warnings), current_capture),
        )
        conn.commit()
        preserved = True
        staging.remove_captured_inbox(inbox_items)
        # Refresh the live entry point only after the snapshot is durable so
        # its freshness timestamp never advertises an incomplete capture.
        reports.render_start_here(config, conn)
        if uploaded is not None:
            if not uploaded.done():
                utils.progress("capture: searchable now; still uploading new sessions for the other devices")
            try:
                offsite_snapshot = uploaded.result()
            except Exception as exc:
                warnings.append(f"sharing with the other devices failed, the next backup retries it: {exc}")
                utils.progress(f"capture: {warnings[-1]}")
                status = "local_complete_offsite_failed"
            conn.execute(
                "UPDATE captures SET status=?,offsite_snapshot=?,warnings_json=? WHERE capture_id=?",
                (status, offsite_snapshot, json.dumps(warnings), current_capture),
            )
            conn.commit()
        if check_repository:
            check, lock_recovery = storage.restic_repository_check(config, ["check"])
            utils.progress("capture: repository metadata check complete")
            check_status = "ok" if check.returncode == 0 else "failed"
            check_detail = " ".join(
                value for value in (lock_recovery, check.stdout, check.stderr) if value
            )
            catalog.record_health(conn, "restic-metadata", check_status, utils.compact(check_detail, 1000))
        result = {
            "capture_id": current_capture,
            "status": status,
            "restic_snapshot": local_snapshot,
            "offsite_snapshot": offsite_snapshot,
            "counts": counters,
            "indexing": index_counts,
            "reasoning": reasoning_counts,
            "catalog_snapshot": catalog_snapshot,
            "snapshot_count": known_count,
            "warnings": warnings,
        }
        utils.write_json(state / "latest.json", result)
        reports.render_status(config, conn, snapshot_count=known_count)
        return result
    except Exception as exc:
        for future in background:
            with contextlib.suppress(Exception):
                future.result()
        conn.execute(
            "UPDATE captures SET finished_utc=?,status='failed',error=? WHERE capture_id=?",
            (utils.utc_now(), repr(exc), current_capture),
        )
        conn.commit()
        reports.render_status(config, conn)
        raise
    finally:
        bg_pool.shutdown(wait=True)
        if preserved:  # Also after an interrupted upload, which the next capture then continues.
            os.replace(stage, mirror)
        conn.close()


def import_legacy(config: Dict[str, Any], name: str = "legacy-workspaces-pre-dedup") -> Dict[str, Any]:
    storage.ensure_repository(config)
    paths = [str(pathlib.Path(path).resolve()) for path in config.get("legacy_workspaces", []) if pathlib.Path(path).exists()]
    if not paths:
        raise RuntimeError("no legacy workspaces exist")
    conn = catalog.connect_catalog(config)
    try:
        existing = conn.execute("SELECT * FROM legacy_backups WHERE name=? AND status='complete'", (name,)).fetchone()
        if existing:
            return {"name": name, "snapshot_id": existing["snapshot_id"], "already_complete": True}
        result = storage.restic(
            config,
            ["backup", "--json", "--tag", "agentarchive", "--tag", "legacy", "--tag", name] + paths,
        )
        snapshot = storage.parse_restic_snapshot(result.stdout or "")
        if not snapshot:
            raise RuntimeError("legacy backup completed without a snapshot ID")
        conn.execute(
            "INSERT OR REPLACE INTO legacy_backups(name,created_utc,snapshot_id,paths_json,status) VALUES(?,?,?,?,?)",
            (name, utils.utc_now(), snapshot, json.dumps(paths), "complete"),
        )
        conn.commit()
        check, lock_recovery = storage.restic_repository_check(config, ["check"])
        status = "ok" if check.returncode == 0 else "failed"
        check_detail = " ".join(
            value for value in (lock_recovery, check.stdout, check.stderr) if value
        )
        catalog.record_health(conn, "legacy-restic-check", status, utils.compact(check_detail, 1000))
        return {"name": name, "snapshot_id": snapshot, "paths": paths, "check": status}
    finally:
        conn.close()


def verify_archive(
    config: Dict[str, Any],
    read_data: bool = False,
    *,
    catalog_snapshot_checked: bool = False,
    earlier_check: Optional[concurrent.futures.Future] = None,
    snapshot_count: Optional[int] = None,
) -> Dict[str, Any]:
    """Check the catalog, the repository and a restored sentinel.

    earlier_check is a full repository check that overlapped the capture: only
    the snapshot written since then still needs one. Any doubt repeats it all.
    """
    conn = catalog.connect_catalog(config)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    checks: Dict[str, Any] = {}
    try:
        if catalog_snapshot_checked:
            utils.progress("verify: captured SQLite catalog already passed its integrity check")
            checks["catalog"] = "ok"
        else:
            utils.progress("verify: checking the current SQLite catalog")
            catalog_result = conn.execute("PRAGMA quick_check").fetchone()
            checks["catalog"] = catalog_result[0] if catalog_result else "no result"
        args = ["check"]
        if read_data:
            partition = (dt.datetime.now().timetuple().tm_yday % 30) + 1
            args += ["--read-data-subset", f"{partition}/30"]
        latest = catalog.latest_success(conn)
        sentinel = None
        if latest and latest["restic_snapshot"] and latest["manifest_sha256"]:
            sentinel = pool.submit(
                storage.verify_snapshot_sentinel,
                config,
                str(latest["restic_snapshot"]),
                str(latest["capture_id"]),
                str(latest["manifest_sha256"]),
            )
        utils.progress("verify: checking the local recovery repository and restoring its latest sentinel")
        repo, lock_recovery = None, None
        if earlier_check is not None and latest:
            added = storage.restic(
                config, ["check", "--no-lock", "--tag", f"capture-{latest['capture_id']}"], check=False,
            )
            if added.returncode == 0 and earlier_check.result().returncode == 0:
                repo = added
        if repo is None:
            repo, lock_recovery = storage.restic_repository_check(config, args)
        checks["restic"] = "ok" if repo.returncode == 0 else utils.compact(repo.stderr or repo.stdout, 1000)
        if lock_recovery:
            checks["restic_lock_recovery"] = (
                "ok"
                if repo.returncode == 0
                else utils.compact(lock_recovery, 1000)
            )
            catalog.record_health(
                conn,
                "restic-lock-recovery",
                "ok" if repo.returncode == 0 else "failed",
                lock_recovery,
            )
        if sentinel is not None:
            sentinel_ok, sentinel_detail = sentinel.result()
            checks["restore_sentinel"] = "ok" if sentinel_ok else sentinel_detail
        else:
            checks["restore_sentinel"] = "no successful snapshot with a manifest"
        claude = pathlib.Path(config["sources"].get("claude", {}).get("root", "")).expanduser()
        if "claude" in config["sources"] and claude.is_dir():  # Claude deletes old sessions unless told otherwise.
            with contextlib.suppress(Exception):
                checks["claude_cleanupPeriodDays"] = utils.read_json(claude / "settings.json", {}).get("cleanupPeriodDays")
        status = "ok" if all(value == "ok" or isinstance(value, int) and value >= 3650 for value in checks.values()) else "failed"
        catalog.record_health(conn, "full-verify" if read_data else "verify", status, json.dumps(checks, sort_keys=True))
        reports.render_status(config, conn, snapshot_count=snapshot_count)
        result = {"status": status, "checks": checks,
                  "catalog_basis": "checked capture snapshot" if catalog_snapshot_checked else "live catalog"}
        if lock_recovery:
            result["lock_recovery"] = lock_recovery
        utils.progress(f"verify: complete ({status})")
        return result
    finally:
        pool.shutdown(wait=True)
        conn.close()


def backup_archive(config: Dict[str, Any], reason: str) -> Dict[str, Any]:
    """Run the normal manual capture and verification as one operation."""
    # The capture checks its consistent catalog copy before storing it. Verify
    # that backup once, rather than rescanning the live catalog and repo twice.
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        # Checking everything already stored takes as long as the capture, so they overlap.
        earlier_check = None
        if (pathlib.Path(str(config.get("local_repository") or "")) / "config").is_file():
            earlier_check = pool.submit(storage.restic, config, ["check", "--no-lock"], check=False)
        shared = fetched = None
        if offsite.enabled(config):
            with contextlib.closing(catalog.connect_catalog(config)) as conn:
                known = offsite.known_snapshots(conn)
            shared = pool.submit(offsite.snapshots, config)
            fetched = pool.submit(lambda: offsite.fetch(config, shared.result(), known))
        captured = capture(config, reason, check_repository=False, shared=shared)
        capture_ok = captured.get("status") in SUCCESSFUL_CAPTURE_STATUSES
        verified = verify_archive(
            config, catalog_snapshot_checked=capture_ok, earlier_check=earlier_check,
            snapshot_count=captured.get("snapshot_count"),
        )
        result = {
            "status": "ok" if capture_ok and verified.get("status") == "ok" else "failed",
            "capture": captured,
            "verify": verified,
        }
        if fetched is not None:
            try:  # Another device's sessions must never fail this device's own backup.
                with contextlib.closing(catalog.connect_catalog(config)) as conn:
                    result["pulled"] = offsite.index(config, conn, fetched.result())
            except Exception as exc:
                result["pulled"] = {"error": f"the next backup retries it: {exc}"}
                utils.progress(f"pull: failed, the next backup retries it: {exc}")
    return result
