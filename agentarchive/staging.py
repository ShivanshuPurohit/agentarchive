"""Filtered source staging, incremental file inventories, and manifests."""

from __future__ import annotations

import collections
import concurrent.futures
import contextlib
import gzip
import json
import os
import pathlib
import shutil
import sqlite3
import stat
from privacy_filter import excluded_roots
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from . import common as utils, config as configuration, exclusion, metadata, storage
from .common import HOME, VERSION


def _run_stage_copy(source: pathlib.Path, destination: pathlib.Path) -> List[str]:
    job_warnings: List[str] = []
    storage.refresh_clone(source, destination, job_warnings)
    return job_warnings


def _remove_unlisted(folder: pathlib.Path, destinations: Set[pathlib.Path]) -> None:
    """Drop whatever a kept staging tree holds that this capture does not copy."""
    parents = {parent for destination in destinations for parent in destination.parents}
    for entry in list(os.scandir(folder)):
        path = pathlib.Path(entry.path)
        if path in destinations:
            continue
        if path in parents and entry.is_dir(follow_symlinks=False):
            _remove_unlisted(path, destinations)
        else:
            storage.remove_entry(entry.path)


def _run_stage_sqlite(source: pathlib.Path, destination: pathlib.Path) -> List[str]:
    ok, detail = storage.sqlite_backup(source, destination)
    return [] if ok else [f"SQLite backup failed for {source}: {detail}"]


def _system_sources(config: Dict[str, Any]) -> List[Tuple[str, pathlib.Path]]:
    """Everything that keeps the archiver itself recoverable, except its repository and
    operational database. None of these files contains a restic password."""
    state = configuration.state_root(config)
    capture_label, verify_label = configuration.launchd_labels(config)
    bin_root = state / "bin"
    web_root = bin_root / "agentarchive" / "web"
    agents = HOME / "Library" / "LaunchAgents"
    return [
        *((name, bin_root / name) for name in (
            "agent-archive", "reasoning_index.py", "privacy_filter.py", "transcript_model.py",
            "transcript_viewer.py", "transcript_media.py", "transcript_usage.py",
        )),
        ("agentarchive/web" if web_root.is_dir() else "viewer", web_root if web_root.is_dir() else bin_root / "viewer"),
        *((name, state / name) for name in (
            "README.md", "START_HERE.md", "STATUS.md", "dedup-report.json", "dedup-result.json", "metadata-supplements",
        )),
        ("config.json", pathlib.Path(config.get("config_path") or state / "config.json")),
        ("launchd/capture.plist", agents / f"{capture_label}.plist"),
        ("launchd/verify.plist", agents / f"{verify_label}.plist"),
        *((f"agentarchive/{path.name}", path) for path in sorted((bin_root / "agentarchive").glob("*.py"))),
    ]


def stage_sources(
    config: Dict[str, Any],
    stage: pathlib.Path,
    excluded_files: Optional[Set[Tuple[str, str]]] = None,
    *,
    conn: Optional[sqlite3.Connection] = None,
    stage_entries: Optional[List[metadata.StageEntry]] = None,
) -> List[str]:
    warnings: List[str] = []
    data = stage / "data"
    copy_jobs: List[Tuple[int, pathlib.Path, pathlib.Path]] = []
    sqlite_jobs: List[Tuple[int, str, pathlib.Path, pathlib.Path]] = []
    job_idx = 0
    for harness, definition in config["sources"].items():
        root = pathlib.Path(definition["root"]).expanduser()
        target_root = data / harness
        target_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        for relative in definition.get("paths", []):
            source = root / relative
            if not source.exists() and not source.is_symlink():
                continue
            copy_jobs.append((job_idx, source, target_root / relative))
            job_idx += 1
        for relative in definition.get("sqlite", []):
            source = root / relative
            if not source.is_file():
                continue
            destination = target_root / "sqlite_consistent" / relative
            sqlite_jobs.append((job_idx, harness, source, destination))
            job_idx += 1
    inbox = configuration.state_root(config) / "inbox"
    if inbox.is_dir() and any(inbox.iterdir()):
        copy_jobs.append((job_idx, inbox, data / "hook_inbox"))
        job_idx += 1
    system_sources = [
        (source, data / "agentarchive" / relative)
        for relative, source in _system_sources(config) if source.is_file() or source.is_dir()
    ]
    _remove_unlisted(data, {
        *(job[-1] for job in copy_jobs), *(job[-1] for job in sqlite_jobs), *(target for _, target in system_sources),
    })

    # Start SQLite backups immediately in background threads so fast APFS
    # clonefile copies (~250ms) and transcript privacy scans (~1s) overlap
    # completely underneath large SQLite backups (e.g. thread_history_1.sqlite).
    job_results: Dict[int, List[str]] = {}
    sqlite_pool: Optional[concurrent.futures.ThreadPoolExecutor] = None
    sqlite_futures: List[Tuple[int, str, concurrent.futures.Future]] = []
    try:
        if sqlite_jobs:
            sqlite_pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(sqlite_jobs)))
            for idx, harness, src, dst in sqlite_jobs:
                sqlite_futures.append((idx, harness, sqlite_pool.submit(_run_stage_sqlite, src, dst)))

        if len(copy_jobs) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(copy_jobs))) as pool:
                future_map = {
                    pool.submit(_run_stage_copy, src, dst): idx
                    for idx, src, dst in copy_jobs
                }
                for fut in concurrent.futures.as_completed(future_map):
                    job_results[future_map[fut]] = fut.result()
        else:
            for idx, src, dst in copy_jobs:
                job_results[idx] = _run_stage_copy(src, dst)

        # Wait only for antigravity SQLite backups (conversation_summaries.db, ~15ms)
        # before loading antigravity workspace metadata for privacy checks.
        remaining_sqlite: List[Tuple[int, str, concurrent.futures.Future]] = []
        for idx, harness, fut in sqlite_futures:
            if harness == "antigravity":
                job_results[idx] = fut.result()
            else:
                remaining_sqlite.append((idx, harness, fut))
        sqlite_futures = remaining_sqlite

        sessions = None
        gone = set() if excluded_files is None else excluded_files
        if excluded_roots(config):
            sessions = exclusion.remove_sessions(config, stage, gone, conn)
        system_warnings: List[str] = []
        for source, destination in system_sources:
            storage.refresh_clone(source, destination, system_warnings)

        # Finish the remaining background SQLite backups, which also tell where sessions ran.
        for idx, _, fut in sqlite_futures:
            job_results[idx] = fut.result()
        if sessions is not None:
            system_warnings += exclusion.remove_traces(config, stage, sessions, gone, conn)
    finally:
        if sqlite_pool is not None:
            sqlite_pool.shutdown(wait=True)

    for idx in range(job_idx):
        warnings.extend(job_results.get(idx, ()))
    if sessions is not None and any(sessions.counts.values()):
        detail = ", ".join(f"{name}={count}" for name, count in sorted(sessions.counts.items()) if count)
        warnings.append(f"Left out what belongs to excluded workspaces: {detail}")
    warnings.extend(system_warnings)
    walked = metadata.walk_stage_data(stage)
    if stage_entries is not None:
        stage_entries[:] = walked
    sync_conflicts = [
        f"{harness}/{relpath}"
        for harness, relpath, _, info in walked
        if harness != "agentarchive"
        and relpath != "."
        and stat.S_ISREG(info.st_mode)
        and ".sync-conflict-" in relpath.rsplit("/", 1)[-1]
    ]
    if sync_conflicts:
        warnings.append(
            f"Preserved {len(sync_conflicts)} Syncthing conflict files without indexing "
            f"them; first conflict: {sync_conflicts[0]}"
        )
    return warnings


def pending_inbox_items(config: Dict[str, Any]) -> List[pathlib.Path]:
    root = configuration.state_root(config) / "inbox" / "claude"
    if not root.is_dir():
        return []
    result: List[pathlib.Path] = []
    for session in root.iterdir():
        if not session.is_dir():
            continue
        result.extend(path for path in session.iterdir() if path.is_dir())
    return result


def remove_captured_inbox(items: Sequence[pathlib.Path]) -> None:
    for path in items:
        with contextlib.suppress(OSError):
            shutil.rmtree(path)
        parent = path.parent
        with contextlib.suppress(OSError):
            parent.rmdir()


def prior_files(conn: sqlite3.Connection) -> Dict[Tuple[str, str], sqlite3.Row]:
    return {
        (str(row["harness"]), str(row["relpath"])): row
        for row in conn.execute("SELECT * FROM latest_files WHERE present=1")
    }


def _prior_file_tuples(
    conn: sqlite3.Connection,
) -> Dict[Tuple[str, str], Tuple[str, Any, Any, Any, Any, Any, Any, Any]]:
    cur = conn.cursor()
    cur.row_factory = None
    return {
        (str(r[0]), str(r[1])): (str(r[2]), r[3], r[4], r[5], r[6], r[7], r[8], r[9])
        for r in cur.execute(
            "SELECT harness,relpath,file_type,size_bytes,mtime_ns,mode,uid,gid,sha256,link_target "
            "FROM latest_files WHERE present=1"
        )
    }


def inventory_stage(
    conn: sqlite3.Connection,
    stage: pathlib.Path,
    current_capture: str,
    *,
    stage_entries: Optional[Sequence[metadata.StageEntry]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    previous = _prior_file_tuples(conn)
    rows: List[Dict[str, Any]] = []
    counters = collections.Counter()
    entries = stage_entries if stage_entries is not None else metadata.walk_stage_data(stage)
    current_keys: Set[Tuple[str, str]] = set()
    pending_hashes: List[Tuple[int, str, Optional[Tuple[str, Any, Any, Any, Any, Any, Any, Any]]]] = []
    for harness, relative, full_path, info in entries:
        if relative == "." or stat.S_ISDIR(info.st_mode):
            continue
        key = (harness, relative)
        current_keys.add(key)
        old = previous.get(key)
        mode_bits = stat.S_IMODE(info.st_mode)
        needs_hash = False
        if stat.S_ISLNK(info.st_mode):
            file_type = "symlink"
            link_target = os.readlink(full_path)
            size = len(link_target.encode("utf-8", errors="surrogateescape"))
            digest: Optional[str] = utils.sha256_text("symlink\0" + link_target)
        elif stat.S_ISREG(info.st_mode):
            file_type = "file"
            link_target = None
            size = info.st_size
            if (
                old is not None
                and old[1] == size
                and old[2] == info.st_mtime_ns
                and old[3] == mode_bits
                and old[6]
            ):
                digest = str(old[6])
            else:
                digest = None
                needs_hash = True
        else:
            file_type = "other"
            link_target = None
            size = info.st_size
            digest = None
        row = {
            "capture_id": current_capture,
            "harness": harness,
            "relpath": relative,
            "file_type": file_type,
            "size_bytes": size,
            "mtime_ns": info.st_mtime_ns,
            "mode": mode_bits,
            "uid": info.st_uid,
            "gid": info.st_gid,
            "sha256": digest,
            "link_target": link_target,
            "change_kind": "",
        }
        row_idx = len(rows)
        rows.append(row)
        counters["files"] += 1
        counters["bytes"] += size
        if needs_hash:
            pending_hashes.append((row_idx, full_path, old))
        else:
            if old is None:
                change = "new"
            elif digest != old[6] or file_type != old[0]:
                change = "changed"
            else:
                change = "unchanged"
            row["change_kind"] = change
            counters[change] += 1
    if pending_hashes:
        if len(pending_hashes) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(pending_hashes))) as pool:
                digests = list(
                    pool.map(
                        lambda item: utils.sha256_file(pathlib.Path(item[1])),
                        pending_hashes,
                    )
                )
        else:
            digests = [utils.sha256_file(pathlib.Path(pending_hashes[0][1]))]
        for (row_idx, _, old), digest in zip(pending_hashes, digests):
            row = rows[row_idx]
            row["sha256"] = digest
            if old is None:
                change = "new"
            elif digest != old[6] or row["file_type"] != old[0]:
                change = "changed"
            else:
                change = "unchanged"
            row["change_kind"] = change
            counters[change] += 1
    for (harness, relative), old in sorted(previous.items()):
        if (harness, relative) in current_keys:
            continue
        counters["deleted"] += 1
        rows.append(
            {
                "capture_id": current_capture,
                "harness": harness,
                "relpath": relative,
                "file_type": old[0],
                "size_bytes": old[1],
                "mtime_ns": old[2],
                "mode": old[3],
                "uid": old[4],
                "gid": old[5],
                "sha256": old[6],
                "link_target": old[7],
                "change_kind": "deleted",
            }
        )
    return rows, dict(counters)


def persist_inventory(
    conn: sqlite3.Connection,
    current_capture: str,
    rows: List[Dict[str, Any]],
) -> None:
    fields = (
        "capture_id",
        "harness",
        "relpath",
        "file_type",
        "size_bytes",
        "mtime_ns",
        "mode",
        "uid",
        "gid",
        "sha256",
        "link_target",
        "change_kind",
    )
    changed_rows = [row for row in rows if row["change_kind"] != "unchanged"]
    if changed_rows:
        conn.executemany(
            f"INSERT INTO files({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",
            [[row.get(field) for field in fields] for row in changed_rows],
        )
    cur = conn.cursor()
    cur.row_factory = None
    existing_meta = {
        (str(r[0]), str(r[1])): (r[2], r[3], r[4], r[5])
        for r in cur.execute(
            "SELECT harness,relpath,mtime_ns,mode,uid,gid FROM latest_files WHERE present=1"
        )
    }
    meta_refreshes: List[Tuple[Any, Any, Any, Any, str, str]] = []
    deleted_params: List[Tuple[str, str, str]] = []
    upsert_params: List[Tuple[Any, ...]] = []
    for row in rows:
        # Complete per-capture inventories already live in the checksummed
        # compressed manifest. SQLite only needs changes and current state.
        kind = row["change_kind"]
        if kind == "unchanged":
            # Refresh drifted mtime/mode metadata when SHA-256 matched so future
            # captures do not re-hash unchanged files forever.
            key = (row["harness"], row["relpath"])
            meta_tuple = (row["mtime_ns"], row["mode"], row["uid"], row["gid"])
            prev_meta = existing_meta.get(key)
            if prev_meta is not None and prev_meta != meta_tuple:
                meta_refreshes.append((*meta_tuple, row["harness"], row["relpath"]))
            continue
        if kind == "deleted":
            deleted_params.append((current_capture, row["harness"], row["relpath"]))
            continue
        upsert_params.append(
            (
                row["harness"],
                row["relpath"],
                row["file_type"],
                row["size_bytes"],
                row["mtime_ns"],
                row["mode"],
                row["uid"],
                row["gid"],
                row["sha256"],
                row["link_target"],
                current_capture,
                current_capture,
            )
        )
    if meta_refreshes:
        conn.executemany(
            "UPDATE latest_files SET mtime_ns=?,mode=?,uid=?,gid=? WHERE harness=? AND relpath=?",
            meta_refreshes,
        )
    if deleted_params:
        conn.executemany(
            "UPDATE latest_files SET present=0,last_capture=? WHERE harness=? AND relpath=?",
            deleted_params,
        )
    if upsert_params:
        conn.executemany(
            """
            INSERT INTO latest_files(
                harness,relpath,file_type,size_bytes,mtime_ns,mode,uid,gid,sha256,
                link_target,present,first_capture,last_capture
            ) VALUES(?,?,?,?,?,?,?,?,?,?,1,?,?)
            ON CONFLICT(harness,relpath) DO UPDATE SET
                file_type=excluded.file_type,size_bytes=excluded.size_bytes,
                mtime_ns=excluded.mtime_ns,mode=excluded.mode,uid=excluded.uid,
                gid=excluded.gid,sha256=excluded.sha256,link_target=excluded.link_target,
                present=1,last_capture=excluded.last_capture
            """,
            upsert_params,
        )


def _write_manifest_gz(manifest: pathlib.Path, rows: List[Dict[str, Any]]) -> str:
    with gzip.open(str(manifest), "wt", encoding="utf-8", compresslevel=6) as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    os.chmod(manifest, 0o600)
    return utils.sha256_file(manifest)


def write_manifest(
    config: Dict[str, Any],
    stage: pathlib.Path,
    current_capture: str,
    reason: str,
    rows: List[Dict[str, Any]],
    counters: Dict[str, int],
    warnings: List[str],
    *,
    stage_entries: Optional[Sequence[metadata.StageEntry]] = None,
    platform_metadata_future: Optional[concurrent.futures.Future] = None,
) -> Tuple[pathlib.Path, str]:
    meta = stage / "meta"
    meta.mkdir(parents=True, exist_ok=True, mode=0o700)
    manifest = meta / "manifest.jsonl.gz"
    if platform_metadata_future is not None:
        digest = _write_manifest_gz(manifest, rows)
        platform_metadata, platform_digest, platform_entries, platform_warnings = (
            platform_metadata_future.result()
        )
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            manifest_future = pool.submit(_write_manifest_gz, manifest, rows)
            platform_future = pool.submit(metadata.write_platform_metadata, stage, entries=stage_entries)
            digest = manifest_future.result()
            platform_metadata, platform_digest, platform_entries, platform_warnings = platform_future.result()
    warnings.extend(platform_warnings)
    capture_meta = {
        "schema_version": 1,
        "capture_id": current_capture,
        "created_utc": utils.utc_now(),
        "reason": reason,
        "agentarchive_version": VERSION,
        "manifest_sha256": digest,
        "platform_metadata_path": platform_metadata.name,
        "platform_metadata_sha256": platform_digest,
        "platform_metadata_entries": platform_entries,
        "counts": counters,
        "warnings": warnings,
        "sources": {
            name: {
                "root": definition["root"],
                "selected_paths": definition.get("paths", []),
                "consistent_sqlite": definition.get("sqlite", []),
                "excluded_classes": definition.get("excluded", []),
            }
            for name, definition in config["sources"].items()
        },
    }
    utils.write_json(meta / "capture.json", capture_meta)
    utils.write_json(
        meta / "restore-sentinel.json",
        {
            "capture_id": current_capture,
            "manifest_sha256": digest,
            "platform_metadata_path": platform_metadata.name,
            "platform_metadata_sha256": platform_digest,
            "created_utc": capture_meta["created_utc"],
        },
    )
    stable_manifest = configuration.state_root(config) / "manifests" / f"{current_capture}.jsonl.gz"
    shutil.copy2(manifest, stable_manifest)
    os.chmod(stable_manifest, 0o600)
    return manifest, digest
