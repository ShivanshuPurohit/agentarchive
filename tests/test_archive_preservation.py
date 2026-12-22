"""Preservation behavior preserved from the original archive test suite."""

import concurrent.futures
import json
import inspect
import pathlib
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock
import agent_archive as aa
from agentarchive import capture, catalog, metadata, recovery, storage


class ArchivePreservationTests(unittest.TestCase):
    def test_capture_never_scans_prior_staging_trees_implicitly(self):
        source = inspect.getsource(aa.capture)
        self.assertNotIn("recover_incomplete_stages", source)
        self.assertNotIn("audit_staging", source)
        self.assertIn("prior staging trees are not scanned", source)

    def test_restic_check_removes_only_stale_locks_and_retries_once(self):
        locked = subprocess.CompletedProcess([], 11, "", "repository locked")
        unlocked = subprocess.CompletedProcess([], 0, "successfully removed 3 locks", "")
        checked = subprocess.CompletedProcess([], 0, "no errors", "")
        with mock.patch.object(
            storage,
            "restic",
            side_effect=[locked, unlocked, checked],
        ) as mocked:
            result, recovery = aa.restic_repository_check({}, ["check"])
        self.assertIs(result, checked)
        self.assertIn("removed 3 locks", recovery)
        self.assertEqual(mocked.call_args_list[1].args[1], ["unlock"])
        self.assertNotIn("--remove-all", mocked.call_args_list[1].args[1])
        self.assertEqual(mocked.call_args_list[2].args[1], ["check"])

    def test_restic_check_leaves_active_lock_as_failure(self):
        locked = subprocess.CompletedProcess([], 11, "", "repository locked")
        unlocked = subprocess.CompletedProcess([], 0, "successfully removed 0 locks", "")
        still_locked = subprocess.CompletedProcess([], 11, "", "repository locked")
        with mock.patch.object(
            storage,
            "restic",
            side_effect=[locked, unlocked, still_locked],
        ):
            result, recovery = aa.restic_repository_check({}, ["check"])
        self.assertEqual(result.returncode, 11)
        self.assertIn("removed 0 locks", recovery)

    def test_restic_check_does_not_unlock_other_failures(self):
        failed = subprocess.CompletedProcess([], 1, "", "repository damaged")
        with mock.patch.object(storage, "restic", return_value=failed) as mocked:
            result, recovery = aa.restic_repository_check({}, ["check"])
        self.assertIs(result, failed)
        self.assertIsNone(recovery)
        mocked.assert_called_once_with({}, ["check"], check=False)

    def test_backup_archive_runs_capture_then_verification(self):
        captured = {"status": "complete", "capture_id": "capture-1"}
        verified = {"status": "ok", "checks": {"restic": "ok"}}
        with mock.patch.object(capture, "capture", return_value=captured) as capture_mock:
            with mock.patch.object(capture, "verify_archive", return_value=verified) as verify_mock:
                result = aa.backup_archive({}, "manual-user-request")
        self.assertEqual(result["status"], "ok")
        self.assertIs(result["capture"], captured)
        self.assertIs(result["verify"], verified)
        capture_mock.assert_called_once_with({}, "manual-user-request", check_repository=False, shared=None)
        verify_mock.assert_called_once_with({}, catalog_snapshot_checked=True, earlier_check=None, snapshot_count=None)

    def test_backup_does_not_reuse_a_failed_capture_check_or_hide_verify_failure(self):
        for captured_status, verified_status in (("failed", "ok"), ("complete", "failed")):
            with self.subTest(capture=captured_status, verify=verified_status):
                with mock.patch.object(capture, "capture", return_value={"status": captured_status}):
                    with mock.patch.object(capture, "verify_archive", return_value={"status": verified_status}) as verify_mock:
                        result = aa.backup_archive({}, "test")
                self.assertEqual(result["status"], "failed")
                verify_mock.assert_called_once_with(
                    {}, catalog_snapshot_checked=captured_status == "complete", earlier_check=None,
                    snapshot_count=None)

    def test_backup_uses_explicit_parent_snapshot(self):
        previous = "a" * 64
        created = "b" * 64
        listed = subprocess.CompletedProcess(
            [],
            0,
            json.dumps([
                {
                    "id": previous,
                    "time": "2026-07-25T00:00:00Z",
                    "tags": [
                        "agentarchive",
                        "local",
                        "capture-20260725T000000.000000Z",
                    ],
                },
                {
                    "id": "d" * 64,
                    "time": "2026-07-27T00:00:00Z",
                    "tags": [
                        "agentarchive",
                        "local",
                        "capture-20260724T000000.000000Z",
                    ],
                },
                {
                    "id": "c" * 64,
                    "time": "2026-07-21T00:00:00Z",
                    "tags": ["agentarchive", "local", "metadata-supplement"],
                },
            ]),
            "",
        )
        backed_up = subprocess.CompletedProcess(
            [], 0, json.dumps({"snapshot_id": created}) + "\n", ""
        )
        with tempfile.TemporaryDirectory() as temp:
            stage = pathlib.Path(temp)
            (stage / "data").mkdir()
            (stage / "meta").mkdir()
            with mock.patch.object(storage, "restic", side_effect=[listed, backed_up]) as mocked:
                snapshot = aa.backup_stage({}, stage, "capture")
        self.assertEqual(snapshot, created)
        backup_args = mocked.call_args_list[1].args[1]
        self.assertIn("--parent", backup_args)
        self.assertIn("--ignore-inode", backup_args)
        self.assertIn("--no-scan", backup_args)
        self.assertIn(previous, backup_args)
        self.assertNotIn("latest", backup_args)

    def test_authoritative_catalog_snapshot_omits_derived_blocks_and_passes_quick_check(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            config = aa.default_config(root / "state")
            aa.ensure_private_tree(root / "state")
            conn = aa.connect_catalog(config)
            try:
                conn.execute(
                    "INSERT INTO captures(capture_id,started_utc,reason,status) VALUES('c1','2026-12-12T00:00:00Z','test','complete')"
                )
                conn.execute(
                    "INSERT INTO records(record_id,kind,title,body,created_utc,updated_utc) "
                    "VALUES('r1','decision','keep me','authoritative','2026-12-12T00:00:00Z','2026-12-12T00:00:00Z')"
                )
                conn.execute(
                    "INSERT INTO sessions(harness,session_id,cwd,updated_capture) VALUES('claude','s1','/pub','c1')"
                )
                cur = conn.execute(
                    "INSERT INTO blocks(harness,session_id,source_relpath,line_no,block_index,text,text_sha256,capture_id) "
                    "VALUES('claude','s1','projects/a.jsonl',1,0,'derived body','h1','c1')"
                )
                conn.execute(
                    "INSERT INTO blocks_fts(rowid,text,harness,session_id,source_relpath,line_no,block_id,role,kind,tool_name) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (cur.lastrowid, "derived body", "claude", "s1", "projects/a.jsonl", 1, cur.lastrowid, "user", "text", ""),
                )
                conn.commit()
                stage = root / "stage"
                evidence = aa.backup_catalog_to_stage(conn, stage, validate=True)
                self.assertEqual(evidence["method"], "authoritative-catalog-export")
                self.assertEqual(evidence["integrity"], "ok")
                catalog.validate_live_metadata(conn)
            finally:
                conn.close()
            snap_db = stage / "meta" / "catalog.sqlite"
            self.assertTrue(snap_db.is_file())
            self.assertFalse(pathlib.Path(str(snap_db) + "-wal").exists())
            self.assertFalse(pathlib.Path(str(snap_db) + "-shm").exists())
            snap = catalog.open_readonly(snap_db)
            try:
                self.assertEqual(snap.execute("PRAGMA quick_check").fetchone()[0], "ok")
                self.assertEqual(snap.execute("SELECT title FROM records WHERE record_id='r1'").fetchone()[0], "keep me")
                self.assertEqual(snap.execute("SELECT COUNT(*) FROM captures").fetchone()[0], 1)
                self.assertEqual(snap.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1)
                self.assertEqual(snap.execute("SELECT COUNT(*) FROM blocks").fetchone()[0], 0)
            finally:
                snap.close()

    def test_sqlite_online_backup(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            source = root / "source.sqlite"
            destination = root / "dest.sqlite"
            conn = sqlite3.connect(source)
            conn.execute("CREATE TABLE values_table(value TEXT)")
            conn.execute("INSERT INTO values_table VALUES('treasure')")
            conn.commit()
            ok, detail = aa.sqlite_backup(source, destination)
            conn.close()
            self.assertTrue(ok, detail)
            self.assertEqual(list(root.glob(".dest.sqlite.tmp-*-wal")), [])
            self.assertEqual(list(root.glob(".dest.sqlite.tmp-*-shm")), [])
            copied = sqlite3.connect(destination)
            self.assertEqual(copied.execute("SELECT value FROM values_table").fetchone()[0], "treasure")
            copied.close()

    def test_platform_metadata_sidecar_serializes_raw_xattr_values(self):
        with tempfile.TemporaryDirectory() as temp:
            stage = pathlib.Path(temp) / "stage"
            target = stage / "data" / "codex" / "session.jsonl"
            target.parent.mkdir(parents=True)
            target.write_text("{}\n", encoding="utf-8")
            xattrs = [
                {
                    "name": "com.example.provenance",
                    "size_bytes": 3,
                    "sha256": aa.hashlib.sha256(b"\x01\x02\x03").hexdigest(),
                    "value_base64": "AQID",
                }
            ]
            with mock.patch.object(
                metadata,
                "path_xattrs",
                return_value=(xattrs, None),
            ):
                path, digest, entries, warnings = aa.write_platform_metadata(stage)
            self.assertEqual(entries, 2)
            self.assertEqual(warnings, [])
            self.assertEqual(aa.sha256_file(path), digest)
            rows = [
                json.loads(line)
                for line in path.read_text(encoding="utf-8").splitlines()
            ]
            file_row = next(row for row in rows if row["file_type"] == "file")
            self.assertEqual(
                file_row["xattrs"][0]["value_base64"],
                "AQID",
            )

    def test_snapshot_sentinel_verifies_platform_metadata_sidecar(self):
        metadata = '{"xattrs":[{"value_base64":"AQID"}]}\n'
        digest = aa.hashlib.sha256(metadata.encode("utf-8")).hexdigest()
        sentinel = subprocess.CompletedProcess(
            [],
            0,
            json.dumps(
                {
                    "capture_id": "capture",
                    "manifest_sha256": "manifest",
                    "platform_metadata_path": "platform-metadata.jsonl",
                    "platform_metadata_sha256": digest,
                }
            ),
            "",
        )
        sidecar = subprocess.CompletedProcess([], 0, metadata, "")
        def verify(metadata_dump):
            dumps = {"/meta/restore-sentinel.json": sentinel, "/meta/platform-metadata.jsonl": metadata_dump}
            with mock.patch.object(storage, "restic", side_effect=lambda config, args, **_: dumps[args[-1]]):
                return aa.verify_snapshot_sentinel({}, "snapshot", "capture", "manifest")

        self.assertEqual(verify(sidecar), (True, "ok"))
        ok, detail = verify(subprocess.CompletedProcess([], 0, metadata + "tampered", ""))
        self.assertFalse(ok)
        self.assertIn("digest mismatch", detail)
        self.assertEqual(verify(subprocess.CompletedProcess([], 1, "", "not found")), (False, "not found"))

    def test_verify_targets_the_recorded_latest_successful_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            config = aa.default_config(root / "state")
            config["sources"]["claude"]["root"] = str(root / "claude")
            (root / "claude").mkdir()
            (root / "claude" / "settings.json").write_text(
                json.dumps({"cleanupPeriodDays": 3650}),
                encoding="utf-8",
            )
            aa.ensure_private_tree(root / "state")
            conn = aa.connect_catalog(config)
            conn.execute(
                """
                INSERT INTO captures(
                    capture_id,started_utc,finished_utc,reason,status,
                    restic_snapshot,manifest_sha256
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    "latest-capture",
                    "2026-07-25T20:10:43Z",
                    "2026-07-25T20:11:14Z",
                    "scheduled",
                    "complete",
                    "recorded-snapshot",
                    "recorded-manifest",
                ),
            )
            conn.commit()
            conn.close()
            sentinel = json.dumps({"capture_id": "latest-capture", "manifest_sha256": "recorded-manifest"})
            newest = ["check", "--no-lock", "--tag", "capture-latest-capture"]

            def verify(earlier=None, broken=()):
                """Statuses by command; `broken` names the checks that find damage."""
                calls = []

                def restic(_config, args, **_):
                    calls.append(args)
                    if args[0] == "dump":
                        return subprocess.CompletedProcess([], 0, sentinel, "")
                    return subprocess.CompletedProcess([], int(tuple(args) in broken), "[]", "damaged")

                check = None
                if earlier is not None:
                    check = concurrent.futures.Future()
                    check.set_result(subprocess.CompletedProcess([], earlier, "", ""))
                with mock.patch.object(storage, "restic", side_effect=restic):
                    status = aa.verify_archive(config, earlier_check=check)["status"]
                self.assertEqual({args[2] for args in calls if args[0] == "dump"}, {"recorded-snapshot"})
                return status, [args for args in calls if args[0] == "check"]

            self.assertEqual(verify(), ("ok", [["check"]]))
            # A clean check that overlapped the capture leaves only the new snapshot to check.
            self.assertEqual(verify(earlier=0), ("ok", [newest]))
            # Any doubt about either part repeats the whole check, and that one decides.
            self.assertEqual(verify(earlier=1), ("ok", [newest, ["check"]]))
            self.assertEqual(verify(earlier=0, broken=[tuple(newest)]), ("ok", [newest, ["check"]]))
            self.assertEqual(verify(earlier=1, broken=[("check",)]), ("failed", [newest, ["check"]]))

    def test_copy_clone_preserves_directory_symlinks_mtime_and_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            src = root / "src"
            (src / "sub").mkdir(parents=True)
            data_file = src / "sub" / "hello.txt"
            data_file.write_text("payload", encoding="utf-8")
            aa.os.chmod(data_file, 0o640)
            aa.os.utime(data_file, ns=(1_700_000_000_000_000_000, 1_700_000_000_123_456_000))
            link = src / "sub" / "link"
            link.symlink_to("hello.txt")
            src_stat = data_file.stat()

            dst_fast = root / "dst_fast"
            warnings_fast = []
            storage.copy_clone(src, dst_fast, warnings_fast)
            self.assertEqual(warnings_fast, [])
            cloned_file = dst_fast / "sub" / "hello.txt"
            self.assertEqual(cloned_file.read_text(encoding="utf-8"), "payload")
            self.assertEqual(cloned_file.stat().st_mtime_ns, src_stat.st_mtime_ns)
            self.assertEqual(aa.stat.S_IMODE(cloned_file.stat().st_mode), 0o640)
            self.assertTrue((dst_fast / "sub" / "link").is_symlink())
            self.assertEqual(aa.os.readlink(dst_fast / "sub" / "link"), "hello.txt")

            dst_fallback = root / "dst_fallback"
            warnings_fb = []
            with mock.patch.object(storage, "_macos_clonefile", return_value=False):
                storage.copy_clone(src, dst_fallback, warnings_fb)
            self.assertEqual(warnings_fb, [])
            fb_file = dst_fallback / "sub" / "hello.txt"
            self.assertEqual(fb_file.read_text(encoding="utf-8"), "payload")
            self.assertEqual(fb_file.stat().st_mtime_ns, src_stat.st_mtime_ns)
            self.assertTrue((dst_fallback / "sub" / "link").is_symlink())
