"""The kept staging copy must equal a fresh one after any change, and leave everything else untouched."""
import json
import os
import pathlib
import random
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import agent_archive as aa
from agentarchive import capture, common, indexing, staging, storage


def contents(root):
    """Everything a snapshot restores: type, mode, times and bytes of each entry."""
    result = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            value = ("dir", info.st_mode)
        elif stat.S_ISLNK(info.st_mode):
            value = ("link", os.readlink(path))
        else:
            value = ("file", info.st_mode, info.st_mtime_ns, path.read_bytes())
        result[path.relative_to(root).as_posix()] = value
    return result


def change(root, rng):
    """One random edit of the kind live agent folders see."""
    entries = sorted(root.rglob("*"))
    files = [path for path in entries if path.is_file() and not path.is_symlink()]
    folders = [root] + [path for path in entries if path.is_dir() and not path.is_symlink()]
    kind, name = rng.randrange(9), f"n{rng.randrange(10 ** 9)}"
    target = rng.choice(files) if files else None
    if kind == 0 or target is None:
        (rng.choice(folders) / name).write_bytes(rng.randbytes(20) if hasattr(rng, "randbytes") else os.urandom(20))
    elif kind == 1:
        with target.open("ab") as handle:
            handle.write(b"appended\n")
    elif kind == 2:  # The same size and time, different bytes.
        info = target.stat()
        target.write_bytes(os.urandom(info.st_size))
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
    elif kind == 3:
        target.unlink()
    elif kind == 4:
        os.replace(target, rng.choice(folders) / name)
    elif kind == 5:
        target.chmod(rng.choice((0o600, 0o640, 0o755)))
    elif kind == 6:  # A file becomes a folder.
        target.unlink()
        target.mkdir()
        (target / "inner").write_text("inner")
    elif kind == 7:
        (rng.choice(folders) / name).symlink_to(target.name)
    elif len(folders) > 1:
        shutil.rmtree(rng.choice(folders[1:]))


class RefreshTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name).resolve()

    def test_refresh_equals_a_fresh_clone_after_random_changes(self):
        for seed in range(12):
            rng = random.Random(seed)
            source, kept = self.root / f"source{seed}", self.root / f"kept{seed}"
            for number in range(25):
                path = source / f"d{number % 5}" / f"s{number % 3}" / f"f{number}"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"file {number}")
            storage.copy_clone(source, kept, [])
            for step in range(4):
                time.sleep(0.002)
                for _ in range(rng.randrange(1, 6)):
                    change(source, rng)
                warnings = []
                storage.refresh_clone(source, kept, warnings)
                self.assertEqual(warnings, [])
                self.assertEqual(contents(kept), contents(source), f"seed {seed} step {step}")

    def test_only_the_changed_file_gets_a_new_identity(self):
        source, kept = self.root / "source", self.root / "kept"
        for name in ("a/one", "a/two", "b/three"):
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            (source / name).write_text(name)
        storage.copy_clone(source, kept, [])
        before = {path: (path.lstat().st_ino, path.lstat().st_ctime_ns) for path in kept.rglob("*")}
        time.sleep(0.002)
        (source / "a/one").write_text("changed")
        storage.refresh_clone(source, kept, [])
        moved = {path.relative_to(kept).as_posix() for path, was in before.items()
                 if (path.lstat().st_ino, path.lstat().st_ctime_ns) != was}
        self.assertEqual(moved, {"a", "a/one"})

    def test_kept_copy_drops_what_a_capture_no_longer_copies(self):
        data = self.root / "data"
        for name in ("codex/sessions/x", "codex/old/x", "claude/projects/x", "gone/deep/x"):
            (data / name).parent.mkdir(parents=True)
            (data / name).write_text(name)
        staging._remove_unlisted(data, {data / "codex/sessions", data / "claude/projects/x"})
        self.assertEqual({path.relative_to(data).as_posix() for path in data.rglob("*") if path.is_file()},
                         {"codex/sessions/x", "claude/projects/x"})

    def test_database_changes_still_in_the_log_are_copied_and_look_new(self):
        source, copy = self.root / "live.db", self.root / "stage/live.db"
        conn = sqlite3.connect(source)
        self.addCleanup(conn.close)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE t(value)")
        conn.commit()

        def staged():
            self.assertTrue(storage.sqlite_backup(source, copy)[0])
            with sqlite3.connect(copy) as check:
                rows = check.execute("SELECT count(*) FROM t").fetchone()[0]
            check.close()
            return rows, copy.stat().st_mtime_ns, copy.stat().st_ino

        first = staged()
        self.assertEqual(staged(), first, "an unchanged database is not copied again")
        time.sleep(0.002)
        main_file = source.stat().st_mtime_ns
        conn.execute("INSERT INTO t VALUES('only in the log')")
        conn.commit()
        self.assertEqual(source.stat().st_mtime_ns, main_file)
        second = staged()
        self.assertEqual(second[0], first[0] + 1)
        self.assertNotEqual(second[1], first[1], "restic compares times, so the copy needs a new one")

    def test_captures_reuse_the_copy_and_apply_a_new_exclusion_to_it(self):
        projects = self.root / "claude/projects"
        sessions = {name: f"{digit * 8}-1111-4111-8111-111111111111" for name, digit in (("public", "1"), ("later", "2"))}
        for name, session in sessions.items():
            path = projects / f"-work-{name}" / f"{session}.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"sessionId": session, "cwd": f"/work/{name}", "timestamp": "2026-08-01T00:00:00Z",
                                        "message": {"role": "user", "content": f"{name} words"}}) + "\n")
        config = aa.default_config(self.root / "state")
        config["sources"] = {"claude": {"root": str(self.root / "claude"), "paths": ["projects"], "sqlite": []}}
        config["legacy_indexes"] = []
        staged = []

        def backup_stage(_config, stage, _capture, **_):
            staged.append({path.name: path.stat().st_ino for path in (stage / "data").rglob("*.jsonl")})
            return "a" * 64

        with mock.patch.object(storage, "ensure_repository", return_value=[]), \
                mock.patch.object(storage, "backup_stage", side_effect=backup_stage), \
                mock.patch.object(common, "progress"):
            capture.capture(config, "test", check_repository=False)
            capture.capture(config, "test", check_repository=False)
            config["excluded_workspaces"] = ["/work/later"]
            capture.capture(config, "test", check_repository=False)
        self.assertEqual(set(staged[0]), {f"{session}.jsonl" for session in sessions.values()})
        self.assertEqual(staged[1], staged[0], "nothing changed, so every staged file is the same one")
        self.assertEqual(set(staged[2]), {f"{sessions['public']}.jsonl"})
        self.assertFalse(any("later" in path.name for path in (self.root / "state/mirror").rglob("*")))
        self.assertEqual(list((self.root / "state/staging").iterdir()), [])
        self.assertEqual({hit["session_id"] for hit in aa.search_archive(config, "later words")}, {sessions["public"]})


class ScanTests(unittest.TestCase):
    def test_references_match_the_definition(self):
        links = "https://github.com/a/b/pull/12 HTTPS://GitHub.com/a/b/issues/7 https://github.com/a/b/pull/12"
        self.assertEqual(indexing.find_references(links), [
            ("github_pr", "https://github.com/a/b/pull/12"), ("github_issue", "HTTPS://GitHub.com/a/b/issues/7"),
        ])
        definition = re.compile(r"(?<![0-9a-f])[0-9a-f]{12,40}(?![0-9a-f])", re.I)
        rng = random.Random(3)
        for _ in range(400):
            text = "".join(rng.choice(["0a", "F9", "é", " ", "g", "-", "b" * 11, "c" * 40, "\ud800"]) for _ in range(30))
            expected = list(dict.fromkeys(match.group(0).lower() for match in definition.finditer(text)))
            self.assertEqual([value for _, value in indexing.find_references(text)], expected, repr(text))

    def test_parallel_keeps_order_in_worker_processes(self):
        items = ["x" * size for size in range(200)]
        self.assertEqual(list(common.parallel(len, items, 1 << 30)), list(range(200)))
        self.assertEqual(list(common.parallel(len, items, 0)), list(range(200)))


if __name__ == "__main__":
    unittest.main()
