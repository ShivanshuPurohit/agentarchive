"""Compact redundant derived state without deleting rollout or snapshot history."""

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import gzip
import hashlib
import itertools
import json
import pathlib
import shutil
import sqlite3
from transcript_model import source_variant
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from . import catalog, common as utils, config as configuration, indexing, reports, storage


INVENTORY_FIELDS = (
    "harness", "relpath", "file_type", "size_bytes", "mtime_ns", "mode", "uid", "gid",
    "sha256", "link_target", "change_kind",
)


def evidence_fingerprint(conn: sqlite3.Connection) -> Dict[str, Any]:
    digest = hashlib.sha256()
    count = 0
    for row in conn.execute("SELECT block_id,text_sha256 FROM blocks ORDER BY block_id"):
        digest.update(f"{row[0]}:{row[1]}\n".encode())
        count += 1
    return {"blocks": count, "identity_sha256": digest.hexdigest()}


def compact_catalog(config: Dict[str, Any], apply: bool = False) -> Dict[str, Any]:
    """Require exact manifest replacement and preserve every block ID/hash."""
    path = catalog.catalog_path(config)
    conn = catalog.connect_catalog_readonly(config)
    eligible, retained = [], []
    redundant = 0
    try:
        schema = conn.execute("SELECT sql FROM sqlite_master WHERE name='blocks_fts'").fetchone()[0]
        external = "content='blocks'" in schema.replace(" ", "").replace('"', "'")
        before = evidence_fingerprint(conn)
        captures = conn.execute(
            "SELECT f.capture_id,count(*) AS rows,c.manifest_sha256 FROM files f "
            "JOIN captures c USING(capture_id) WHERE f.change_kind='unchanged' GROUP BY f.capture_id"
        ).fetchall()
        for index, capture in enumerate(captures):
            manifest = configuration.state_root(config) / "manifests" / f"{capture['capture_id']}.jsonl.gz"
            if not manifest.is_file() or utils.sha256_file(manifest) != capture["manifest_sha256"]:
                retained.append(capture["capture_id"])
                continue
            with gzip.open(manifest, "rt", encoding="utf-8") as handle:
                full = [json.loads(line) for line in handle]
            expected = {tuple(row.get(field) for field in INVENTORY_FIELDS)
                        for row in full if row.get("change_kind") == "unchanged"}
            actual = {tuple(row[field] for field in INVENTORY_FIELDS) for row in conn.execute(
                "SELECT * FROM files WHERE capture_id=? AND change_kind='unchanged'", (capture["capture_id"],),
            )}
            if expected != actual or len(expected) != capture["rows"]:
                retained.append(capture["capture_id"])
                continue
            eligible.append(capture["capture_id"])
            redundant += capture["rows"]
            if index % 25 == 0:
                utils.progress(f"compact: checked {index + 1}/{len(captures)} capture manifests")
        result = {"applied": False, "before_bytes": path.stat().st_size,
                  "evidence": before, "external_content_index": external,
                  "redundant_inventory_rows": redundant, "retained_unverified_captures": retained}
        if not apply:
            return result
        if not external:
            mismatch = conn.execute(
                "SELECT count(*) FROM blocks_fts f LEFT JOIN blocks b ON b.block_id=f.block_id "
                "WHERE b.block_id IS NULL OR b.text != f.text"
            ).fetchone()[0]
            if mismatch:
                raise RuntimeError(f"refusing to replace FTS: {mismatch} rows differ from source blocks")
    finally:
        conn.close()
    rollback = path.with_name("catalog.compact-rollback.sqlite")
    if rollback.exists():
        raise RuntimeError(f"a previous compaction rollback still exists: {rollback}")
    conn = catalog.connect_catalog(config)
    try:
        utils.progress("compact: saving consistent rollback catalog")
        backup = sqlite3.connect(str(rollback))
        try:
            conn.backup(backup)
        finally:
            backup.close()
        rollback.chmod(0o600)
        with conn:
            if not external:
                utils.progress("compact: rebuilding search over existing text, without a second text copy")
                conn.execute("DROP TABLE blocks_fts")
                conn.execute(catalog.BLOCKS_FTS_SQL)
                conn.execute("INSERT INTO blocks_fts(blocks_fts) VALUES('rebuild')")
            conn.executemany("DELETE FROM files WHERE capture_id=? AND change_kind='unchanged'",
                             [(capture_id,) for capture_id in eligible])
            conn.execute("INSERT INTO blocks_fts(blocks_fts,rank) VALUES('integrity-check',1)")
            if evidence_fingerprint(conn) != before:
                raise RuntimeError("compaction changed evidence identities; transaction rolled back")
        utils.progress("compact: reclaiming unused database pages")
        conn.execute("VACUUM")
        if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError(f"compacted catalog check failed; rollback retained at {rollback}")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        result.update(applied=True, external_content_index=True, after_bytes=path.stat().st_size)
        result["reclaimed_bytes"] = result["before_bytes"] - result["after_bytes"]
        receipt = configuration.state_root(config) / "audits" / f"compact-{utils.capture_id()}.json"
        utils.write_json(receipt, result)
        result["receipt"] = str(receipt)
        rollback.unlink()
        return result
    finally:
        conn.close()


_BASE64_MARKERS = ("iVBORw0KGgo", "/9j/4AAQ", "R0lGODlh", "R0lGODdh", "UklGR", "data:image/", '"base64":', '"type": "base64"')
_METADATA_ONLY_KEYS = {
    "type", "kind", "tool_use_id", "is_error", "interrupted", "isImage",
    "noOutputExpected", "mime_type", "media_type", "filePath", "numLines",
    "startLine", "totalLines", "file", "source", "result", "content",
    "originalSize", "width", "height", "dimensions", "format",
}


def _has_meaningful_text(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip()) and not indexing._is_base64_media_string(value)
    if isinstance(value, list):
        return any(_has_meaningful_text(item) for item in value)
    if isinstance(value, dict):
        for k, v in value.items():
            if k in _METADATA_ONLY_KEYS and isinstance(v, (str, bool, int, float)):
                continue
            if _has_meaningful_text(v):
                return True
    return False


def is_pure_base64_image_block(text: str) -> bool:
    """Return True only when a block is an unsearchable base64 image dump with no real text."""
    if len(text) < 8192:
        return False
    if not any(marker in text for marker in _BASE64_MARKERS):
        return False
    stripped = text.strip()
    if indexing._is_base64_media_string(stripped):
        return True
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except Exception:
            return False
        cleaned = indexing._strip_base64_media(parsed)
        return not _has_meaningful_text(cleaned)
    return False


def is_redundant_claude_tool_use_result(tool_text: str, user_texts: Sequence[str]) -> bool:
    """Return True only when a Claude role='tool' toolUseResult block adds no text absent from the same line's user tool_result."""
    if not user_texts:
        return False
    stripped = tool_text.strip()
    if not stripped.startswith("{"):
        return False
    try:
        parsed = json.loads(stripped)
    except Exception:
        return False
    if not isinstance(parsed, dict) or "result" not in parsed:
        return False
    result_obj = parsed.get("result")
    fragments = indexing._extract_tool_result_strings(result_obj)
    user_joined = "\n".join(user_texts).replace("\r\n", "\n")
    if fragments:
        for frag in fragments:
            norm = frag.strip().replace("\r\n", "\n")
            if norm and norm not in user_joined:
                return False
        return True
    # No extracted text fragments: redundant only if no other substantial text remains after stripping base64.
    cleaned = indexing._strip_base64_media(result_obj)
    return not _has_meaningful_text(cleaned)


def _plan_catalog_prune(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Identify provably redundant catalog blocks without losing any unique session text."""
    # Pass 1: stream Claude lines in index order to detect same-line toolUseResult JSON mirrors with O(1) memory.
    redundant_tool_ids: Set[int] = set()
    redundant_tool_bytes = 0
    cursor = conn.execute(
        "SELECT block_id, source_relpath, line_no, role, text FROM blocks "
        "WHERE harness='claude' AND kind='tool_result' AND role IN ('user', 'tool') "
        "ORDER BY source_relpath, line_no, block_index"
    )
    for _, grp in itertools.groupby(cursor, key=lambda r: (str(r[1]), int(r[2]))):
        users: List[str] = []
        tools: List[Tuple[int, str]] = []
        for bid, _, _, role, txt in grp:
            if role == "user":
                users.append(str(txt))
            else:
                tools.append((int(bid), str(txt)))
        if not users or not tools:
            continue
        for bid, txt in tools:
            if is_redundant_claude_tool_use_result(txt, users):
                redundant_tool_ids.add(bid)
                redundant_tool_bytes += len(txt.encode("utf-8", errors="replace"))

    # Pass 2: find pure base64 image blobs and exact duplicate blocks within each (harness, session_id).
    base64_ids: Set[int] = set()
    base64_bytes = 0
    # Map (harness, session_id, text_sha256) -> (priority, block_id, relpath, byte_len)
    kept_winner: Dict[Tuple[str, str, str], Tuple[int, int, str, int]] = {}
    hook_dup_ids: Set[int] = set()
    hook_dup_bytes = 0
    sess_dup_ids: Set[int] = set()
    sess_dup_bytes = 0

    for bid, harness, sid, rel, sha, blen, txt in conn.execute(
        "SELECT block_id, harness, session_id, source_relpath, text_sha256, "
        "LENGTH(CAST(text AS BLOB)), CASE WHEN LENGTH(text) >= 8192 THEN text ELSE '' END "
        "FROM blocks ORDER BY block_id"
    ):
        bid = int(bid)
        harness = str(harness)
        sid = str(sid)
        rel = str(rel)
        sha = str(sha)
        blen = int(blen or 0)
        if bid in redundant_tool_ids:
            continue
        if blen >= 8192 and txt and is_pure_base64_image_block(str(txt)):
            base64_ids.add(bid)
            base64_bytes += blen
            continue
        is_hook = harness == "claude" and rel.startswith("claude/")
        is_canonical = source_variant(rel) == "canonical" and not is_hook
        priority = 0 if is_canonical else (2 if is_hook else 1)
        key = (harness, sid, sha)
        prev = kept_winner.get(key)
        if prev is None:
            kept_winner[key] = (priority, bid, rel, blen)
            continue
        prev_prio, prev_bid, prev_rel, prev_len = prev
        if (priority, bid) < (prev_prio, prev_bid):
            # Current row is preferred (e.g. canonical over earlier hook_inbox/pre-import); drop previous.
            kept_winner[key] = (priority, bid, rel, blen)
            dropped_bid, dropped_rel, dropped_len = prev_bid, prev_rel, prev_len
        else:
            dropped_bid, dropped_rel, dropped_len = bid, rel, blen
        if harness == "claude" and dropped_rel.startswith("claude/"):
            hook_dup_ids.add(dropped_bid)
            hook_dup_bytes += dropped_len
        else:
            sess_dup_ids.add(dropped_bid)
            sess_dup_bytes += dropped_len

    all_delete_ids = sorted(redundant_tool_ids | base64_ids | hook_dup_ids | sess_dup_ids)
    expected_unique_keys = len(kept_winner)
    return {
        "delete_ids": all_delete_ids,
        "expected_unique_keys": expected_unique_keys,
        "summary": {
            "hook_inbox_duplicate_blocks": len(hook_dup_ids),
            "hook_inbox_duplicate_bytes": hook_dup_bytes,
            "same_session_duplicate_blocks": len(sess_dup_ids),
            "same_session_duplicate_bytes": sess_dup_bytes,
            "redundant_claude_tool_use_results": len(redundant_tool_ids),
            "redundant_claude_tool_use_result_bytes": redundant_tool_bytes,
            "base64_image_blocks": len(base64_ids),
            "base64_image_bytes": base64_bytes,
            "total_blocks_to_delete": len(all_delete_ids),
            "total_raw_text_bytes_to_reclaim": (
                hook_dup_bytes + sess_dup_bytes + redundant_tool_bytes + base64_bytes
            ),
            "unique_session_blocks_preserved": expected_unique_keys,
        },
    }


def _plan_restic_prune(
    config: Dict[str, Any],
    conn: sqlite3.Connection,
    *,
    keep_last: int,
    keep_daily: int,
    keep_weekly: int,
) -> Dict[str, Any]:
    """Select redundant intraday snapshots to forget while protecting any snapshot holding unique deleted files."""
    snapshots = storage.restic_snapshot_inventory(config)
    ordered = sorted(snapshots, key=lambda row: str(row.get("time") or ""))
    snap_by_id = {str(s["id"]): s for s in ordered if s.get("id")}
    if not ordered:
        return {
            "snapshots_before": 0,
            "keep_ids": [],
            "forget_ids": [],
            "protected_for_deleted_files": [],
            "kept_snapshot_ids_after": set(),
        }

    keep_ids: Set[str] = set()
    # 1. Always preserve pinned/legacy snapshots.
    for snap in ordered:
        tags = set(snap.get("tags") or [])
        if tags & {"legacy", "pinned", "keep"}:
            keep_ids.add(str(snap["id"]))
    # 2. Keep latest keep_last snapshots.
    if keep_last > 0:
        for snap in ordered[-keep_last:]:
            keep_ids.add(str(snap["id"]))
    # 3. Keep latest snapshot per calendar day for the last keep_daily distinct days.
    if keep_daily > 0:
        by_day: Dict[str, str] = {}
        for snap in ordered:
            day = str(snap.get("time") or "")[:10]
            if day:
                by_day[day] = str(snap["id"])
        for day in sorted(by_day)[-keep_daily:]:
            keep_ids.add(by_day[day])
    # 4. Keep latest snapshot per ISO year-week for the last keep_weekly distinct weeks.
    if keep_weekly > 0:
        by_week: Dict[Tuple[int, int], str] = {}
        for snap in ordered:
            raw_time = str(snap.get("time") or "")
            with contextlib.suppress(Exception):
                parsed = dt.datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
                iso = parsed.isocalendar()
                by_week[(iso[0], iso[1])] = str(snap["id"])
        for wk in sorted(by_week)[-keep_weekly:]:
            keep_ids.add(by_week[wk])

    # 5. Unique-deleted-file protection guard: never forget the last snapshot holding a non-present deleted file.
    present_files: Set[Tuple[str, str]] = {
        (str(r[0]), str(r[1]))
        for r in conn.execute("SELECT harness, relpath FROM latest_files WHERE present=1")
    }
    # Map capture_id -> (started_utc, restic_snapshot) for captures still in local restic.
    capture_snaps: List[Tuple[str, str, str]] = [
        (str(r[0]), str(r[1]), str(r[2]))
        for r in conn.execute(
            "SELECT capture_id, started_utc, restic_snapshot FROM captures "
            "WHERE restic_snapshot IS NOT NULL ORDER BY started_utc"
        )
        if str(r[2]) in snap_by_id
    ]
    capture_order = {cid: idx for idx, (cid, _, _) in enumerate(capture_snaps)}
    # All capture_id -> started_utc (including already-pruned captures) for deletion chronology.
    all_capture_times = {
        str(r[0]): str(r[1])
        for r in conn.execute("SELECT capture_id, started_utc FROM captures")
    }
    first_local_time = capture_snaps[0][1] if capture_snaps else ""

    # Track deleted non-system files since first local snapshot that are truly absent from latest_files.
    deleted_candidates: Dict[Tuple[str, str], str] = {}
    for cid, harness, rel in conn.execute(
        "SELECT capture_id, harness, relpath FROM files WHERE change_kind='deleted'"
    ):
        harness = str(harness)
        rel = str(rel)
        if harness in ("hook_inbox", "agentarchive"):
            continue
        if (harness, rel) in present_files or (harness, rel + ".zst") in present_files:
            continue
        del_time = all_capture_times.get(str(cid), "")
        if not del_time or (first_local_time and del_time < first_local_time):
            continue
        prev = deleted_candidates.get((harness, rel))
        if prev is None or del_time > prev:
            deleted_candidates[(harness, rel)] = del_time

    protected_reasons: Dict[str, List[str]] = collections.defaultdict(list)
    if deleted_candidates and capture_snaps:
        # For each deleted absent file, find earliest seen time (if known) and ensure at least one kept
        # snapshot exists in [earliest_seen, del_time) holding it.
        created_times: Dict[Tuple[str, str], str] = {}
        for cid, harness, rel in conn.execute(
            "SELECT capture_id, harness, relpath FROM files WHERE change_kind IN ('new', 'changed')"
        ):
            key = (str(harness), str(rel))
            if key not in deleted_candidates:
                continue
            ctime = all_capture_times.get(str(cid), "")
            if ctime and ctime < deleted_candidates[key]:
                prev = created_times.get(key)
                if prev is None or ctime < prev:
                    created_times[key] = ctime
        for key, del_time in sorted(deleted_candidates.items()):
            start_bound = created_times.get(key, "")
            # Eligible local snapshots that existed while this file was alive (started_utc < del_time and >= start_bound).
            eligible = [
                snap_id
                for _, stime, snap_id in capture_snaps
                if stime < del_time and (not start_bound or stime >= start_bound)
            ]
            if not eligible:
                continue
            if any(snap_id in keep_ids for snap_id in eligible):
                continue
            # Promote the latest eligible snapshot to keep_ids so this deleted file is never lost.
            protector = eligible[-1]
            keep_ids.add(protector)
            protected_reasons[protector].append(f"{key[0]}/{key[1]}")

    forget_ids = [str(s["id"]) for s in ordered if str(s["id"]) not in keep_ids]
    keep_ordered = [str(s["id"]) for s in ordered if str(s["id"]) in keep_ids]
    return {
        "snapshots_before": len(ordered),
        "keep_ids": keep_ordered,
        "forget_ids": forget_ids,
        "protected_for_deleted_files": [
            {"snapshot": sid, "deleted_files_count": len(paths), "sample": paths[:5]}
            for sid, paths in sorted(protected_reasons.items())
        ],
        "kept_snapshot_ids_after": set(keep_ordered),
    }


def _plan_artifact_prune(
    config: Dict[str, Any],
    conn: sqlite3.Connection,
    retained_snapshot_ids: Set[str],
) -> Dict[str, Any]:
    state = configuration.state_root(config)
    # Manifests whose capture snapshot is no longer retained locally AND have no unchanged rows in files.
    unchanged_cids = {
        str(r[0])
        for r in conn.execute("SELECT DISTINCT capture_id FROM files WHERE change_kind='unchanged'")
    }
    retained_cids = {
        str(r[0])
        for r in conn.execute("SELECT capture_id, restic_snapshot FROM captures")
        if r[1] and str(r[1]) in retained_snapshot_ids
    }
    orphan_manifests: List[pathlib.Path] = []
    orphan_manifest_bytes = 0
    mdir = state / "manifests"
    if mdir.is_dir():
        for path in sorted(mdir.glob("*.jsonl.gz")):
            if path.name.startswith("raw-replica-"):
                continue
            cid = path.name[:-len(".jsonl.gz")]
            if cid not in retained_cids and cid not in unchanged_cids:
                orphan_manifests.append(path)
                orphan_manifest_bytes += path.stat().st_size

    stale_caches: List[pathlib.Path] = []
    stale_cache_bytes = 0
    cache_root = state / "restic-cache"
    if cache_root.is_dir():
        for path in sorted(cache_root.glob("restic-check-cache-*")):
            if path.is_dir():
                stale_caches.append(path)
                stale_cache_bytes += sum(f.stat().st_size for f in path.rglob("*") if f.is_file())

    obsolete_viewer: Optional[pathlib.Path] = None
    obsolete_viewer_bytes = 0
    old_viewer = state / "bin" / "viewer"
    new_web = state / "bin" / "agentarchive" / "web" / "index.html"
    if old_viewer.is_dir() and new_web.is_file():
        obsolete_viewer = old_viewer
        obsolete_viewer_bytes = sum(f.stat().st_size for f in old_viewer.rglob("*") if f.is_file())

    return {
        "orphan_manifests": orphan_manifests,
        "stale_caches": stale_caches,
        "obsolete_viewer": obsolete_viewer,
        "summary": {
            "orphan_manifests_count": len(orphan_manifests),
            "orphan_manifests_bytes": orphan_manifest_bytes,
            "stale_restic_check_caches": len(stale_caches),
            "stale_restic_check_cache_bytes": stale_cache_bytes,
            "obsolete_bin_viewer_bytes": obsolete_viewer_bytes,
        },
    }


def _dir_size(path: pathlib.Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def prune_archive(
    config: Dict[str, Any],
    *,
    apply: bool = False,
    keep_last: int = 3,
    keep_daily: int = 7,
    keep_weekly: int = 4,
    skip_restic: bool = False,
    skip_catalog: bool = False,
) -> Dict[str, Any]:
    """Prune provably redundant duplicates and intraday snapshots without losing unique history."""
    state = configuration.state_root(config)
    cat_path = catalog.catalog_path(config)
    repo_path = pathlib.Path(config["local_repository"]).expanduser()

    conn = catalog.connect_catalog_readonly(config)
    try:
        catalog_plan = None if skip_catalog else _plan_catalog_prune(conn)
        if skip_restic:
            try:
                retained_snaps = storage.known_restic_snapshot_ids(config)
            except Exception:
                retained_snaps = set()
            restic_plan = None
        else:
            restic_plan = _plan_restic_prune(
                config,
                conn,
                keep_last=keep_last,
                keep_daily=keep_daily,
                keep_weekly=keep_weekly,
            )
            retained_snaps = restic_plan["kept_snapshot_ids_after"]
        artifact_plan = _plan_artifact_prune(config, conn, retained_snaps)
    finally:
        conn.close()

    cat_before = cat_path.stat().st_size if cat_path.is_file() else 0
    repo_before = _dir_size(repo_path) if not skip_restic else 0

    result: Dict[str, Any] = {
        "applied": False,
        "catalog_before_bytes": cat_before,
        "repository_before_bytes": repo_before,
        "catalog": catalog_plan["summary"] if catalog_plan else {"skipped": True},
        "restic": (
            {
                "snapshots_before": restic_plan["snapshots_before"],
                "snapshots_to_keep": len(restic_plan["keep_ids"]),
                "snapshots_to_forget": len(restic_plan["forget_ids"]),
                "protected_for_deleted_files": restic_plan["protected_for_deleted_files"],
                "keep_ids": [s[:12] for s in restic_plan["keep_ids"]],
                "forget_ids": [s[:12] for s in restic_plan["forget_ids"]],
            }
            if restic_plan
            else {"skipped": True}
        ),
        "artifacts": artifact_plan["summary"],
    }
    if not apply:
        result["hint"] = "Preview only. Re-run with --apply to execute verified pruning."
        return result

    # 1. Apply rollback-protected catalog duplicate compaction.
    if catalog_plan and catalog_plan["delete_ids"]:
        rollback = cat_path.with_name("catalog.prune-rollback.sqlite")
        if rollback.exists():
            raise RuntimeError(f"a previous prune rollback still exists: {rollback}")
        conn = catalog.connect_catalog(config)
        try:
            utils.progress(
                f"prune: saving rollback catalog before deleting {len(catalog_plan['delete_ids']):,} duplicate/base64 blocks"
            )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            cloned = utils.run(["/bin/cp", "-c", str(cat_path), str(rollback)], check=False)
            if cloned.returncode != 0 or not rollback.is_file():
                backup_conn = sqlite3.connect(str(rollback))
                try:
                    conn.backup(backup_conn)
                finally:
                    backup_conn.close()
            rollback.chmod(0o600)

            with conn:
                conn.executemany(
                    "DELETE FROM blocks WHERE block_id=?",
                    [(bid,) for bid in catalog_plan["delete_ids"]],
                )
                conn.execute(
                    """
                    DELETE FROM indexed_files
                    WHERE harness='claude' AND relpath LIKE 'claude/%'
                      AND NOT EXISTS (
                          SELECT 1 FROM blocks b
                          WHERE b.harness='claude' AND b.source_relpath=indexed_files.relpath
                      )
                    """
                )
                remaining_unique = conn.execute(
                    "SELECT COUNT(*) FROM (SELECT DISTINCT harness, session_id, text_sha256 FROM blocks)"
                ).fetchone()[0]
                if remaining_unique < catalog_plan["expected_unique_keys"]:
                    raise RuntimeError(
                        f"prune invariant failed: expected >= {catalog_plan['expected_unique_keys']} "
                        f"unique session blocks, found {remaining_unique}; rolled back"
                    )
                utils.progress("prune: rebuilding external-content blocks_fts index")
                conn.execute("DROP TABLE blocks_fts")
                conn.execute(catalog.BLOCKS_FTS_SQL)
                conn.execute("INSERT INTO blocks_fts(blocks_fts) VALUES('rebuild')")
                conn.execute("INSERT INTO blocks_fts(blocks_fts,rank) VALUES('integrity-check',1)")

            utils.progress("prune: reclaiming unused SQLite pages via VACUUM")
            conn.execute("VACUUM")
            qc = conn.execute("PRAGMA quick_check").fetchone()
            if not qc or qc[0] != "ok":
                raise RuntimeError(f"pruned catalog quick_check failed ({qc}); rollback retained at {rollback}")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            rollback.unlink()
        finally:
            conn.close()

    # 2. Apply safe restic forget + prune + check.
    if restic_plan and restic_plan["forget_ids"]:
        utils.progress(f"prune: forgetting {len(restic_plan['forget_ids'])} redundant intraday snapshots")
        storage.restic(config, ["forget"] + restic_plan["forget_ids"], check=True)
        utils.progress("prune: repacking and pruning unreferenced restic data packs")
        storage.restic(config, ["prune", "--cleanup-cache"], check=True)
        utils.progress("prune: verifying local restic repository metadata")
        checked, lock_recovery = storage.restic_repository_check(config, ["check"])
        if checked.returncode != 0:
            raise RuntimeError(
                f"restic check failed after prune: {utils.compact((lock_recovery or '') + ' ' + (checked.stderr or checked.stdout), 1000)}"
            )
        result["restic"]["post_prune_check"] = "ok"

    # 3. Clean up orphaned artifacts.
    removed_manifests = 0
    for path in artifact_plan["orphan_manifests"]:
        with contextlib.suppress(OSError):
            path.unlink()
            removed_manifests += 1
    for path in artifact_plan["stale_caches"]:
        with contextlib.suppress(OSError):
            shutil.rmtree(path)
    if artifact_plan["obsolete_viewer"] is not None:
        with contextlib.suppress(OSError):
            shutil.rmtree(artifact_plan["obsolete_viewer"])

    cat_after = cat_path.stat().st_size if cat_path.is_file() else 0
    repo_after = _dir_size(repo_path) if not skip_restic else 0
    artifacts_reclaimed = (
        artifact_plan["summary"]["orphan_manifests_bytes"]
        + artifact_plan["summary"]["stale_restic_check_cache_bytes"]
        + artifact_plan["summary"]["obsolete_bin_viewer_bytes"]
    )
    result.update(
        applied=True,
        catalog_after_bytes=cat_after,
        catalog_reclaimed_bytes=max(0, cat_before - cat_after),
        repository_after_bytes=repo_after,
        repository_reclaimed_bytes=max(0, repo_before - repo_after),
        artifacts_reclaimed_bytes=artifacts_reclaimed,
        total_reclaimed_bytes=max(0, cat_before - cat_after) + max(0, repo_before - repo_after) + artifacts_reclaimed,
    )
    conn = catalog.connect_catalog(config)
    try:
        reports.render_status(config, conn)
    finally:
        conn.close()
    receipt = state / "audits" / f"prune-{utils.capture_id()}.json"
    utils.write_json(receipt, result)
    result["receipt"] = str(receipt)
    utils.progress(f"prune: complete (reclaimed {result['total_reclaimed_bytes'] / 1e9:.2f} GB)")
    return result
