"""Codex compresses cold rollouts in place; they stay private, searchable, and unchanged."""
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import agent_archive as aa
import reasoning_index
from agentarchive import common
from transcript_model import SourceIndex, transcript_page
from transcript_viewer import Registry

SESSION = "44444444-4444-4444-8444-444444444444"
PRIVATE = "33333333-3333-4333-8333-333333333333"


@unittest.skipUnless(shutil.which("zstd"), "zstd is not installed")
class CompressedRolloutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.temp.name).resolve()
        self.codex = self.root / "codex"
        self.config = aa.default_config(self.root / "state")
        self.config["excluded_workspaces"] = [str(self.root / "private")]
        self.config["sources"] = {
            "codex": {"root": str(self.codex), "paths": ["sessions"], "sqlite": [], "legacy_cutoff_utc": ""}
        }
        aa.ensure_private_tree(self.root / "state")
        self.conn = aa.connect_catalog(self.config)

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def rollout(self, session, workspace, text):
        path = self.codex / f"sessions/2026/08/17/rollout-2026-08-17T00-00-00-{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [
            {"timestamp": "2026-08-17T00:00:00Z", "type": "session_meta",
             "payload": {"id": session, "cwd": str(self.root / workspace)}},
            {"timestamp": "2026-08-17T00:00:01Z", "type": "response_item", "payload": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}},
            {"timestamp": "2026-08-17T00:00:02Z", "type": "event_msg",
             "payload": {"type": "agent_reasoning", "text": f"thinking about {text}"}},
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    def compress(self, path):
        """Replace a rollout the way Codex does: same text, same mtime, `.zst` name."""
        info = path.stat()
        target = path.with_name(path.name + ".zst")
        subprocess.run(["zstd", "-q", "--rm", str(path), "-o", str(target)], check=True)
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
        return target

    def capture(self, name):
        stage = self.root / "state/staging" / name
        stage.mkdir(parents=True)
        self.conn.execute("INSERT INTO captures(capture_id,started_utc,reason,status) VALUES(?,?,'test','capturing')",
                          (name, "2026-08-17T00:00:00Z"))
        entries, excluded = [], set()
        aa.stage_sources(self.config, stage, excluded, conn=self.conn, stage_entries=entries)
        rows, _ = aa.inventory_stage(self.conn, stage, name, stage_entries=entries)
        aa.persist_inventory(self.conn, name, rows)
        stats = aa.index_capture(self.config, self.conn, stage, name, rows, stage_entries=entries)
        reasoning = reasoning_index.index_stage(self.conn, stage, name, stage_entries=entries)
        self.conn.commit()
        return stage, stats, reasoning

    def test_text_size_and_reads_survive_compression(self):
        plain = self.rollout(SESSION, "public", "survives compression " * 40)
        text, before = plain.read_bytes(), plain.stat()
        packed = self.compress(plain)
        after = common.transcript_stat(packed)
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))
        with common.open_transcript(packed) as handle:
            self.assertEqual(handle.read(), text)
        # Every frame-header width: 1, 2, 4 bytes, and a stream that records no size.
        for size in (10, 5_000, 70_000):
            sample = self.root / f"{size}.jsonl"
            sample.write_bytes(os.urandom(size))
            self.assertEqual(common.transcript_stat(self.compress(sample)).st_size, size)
        streamed = self.root / "streamed.jsonl.zst"
        with streamed.open("wb") as handle:
            subprocess.run(["zstd", "-qc"], input=b"x" * 3_000, stdout=handle, check=True)
        self.assertEqual(common.transcript_stat(streamed).st_size, 3_000)

    def test_private_rollout_stays_out_after_codex_compresses_it(self):
        private = self.compress(self.rollout(PRIVATE, "private", "incognito plan"))
        public = self.compress(self.rollout(SESSION, "public", "public plan"))
        stage, _, _ = self.capture("one")
        staged = sorted(path.name for path in (stage / "data").rglob("*.zst"))
        self.assertEqual(staged, [public.name])
        self.assertTrue(private.is_file(), "the live rollout is never touched")
        texts = [row[0] for row in self.conn.execute("SELECT text FROM blocks")]
        self.assertTrue(any("public plan" in text for text in texts))
        self.assertFalse(any("incognito" in text for text in texts))
        self.assertEqual(aa.search_archive(self.config, PRIVATE), [])

    def test_compressed_rollout_is_indexed_once_at_its_original_coordinate(self):
        plain = self.rollout(SESSION, "public", "needle in a cold rollout")
        _, first, _ = self.capture("plain")
        self.assertEqual(first["files_scanned"], 1)
        blocks = self.conn.execute("SELECT count(*) FROM blocks").fetchone()[0]
        self.compress(plain)
        _, second, reasoning = self.capture("compressed")
        self.assertEqual((second["files_scanned"], reasoning["skipped"]), (0, 1), "nothing changed, so nothing is re-read")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM blocks").fetchone()[0], blocks)

    def test_rollout_first_seen_compressed_is_fully_searchable(self):
        self.compress(self.rollout(SESSION, "public", "only ever seen compressed"))
        _, stats, reasoning = self.capture("new-device")
        self.assertEqual((stats["files_scanned"], reasoning["indexed"]), (1, 1))
        relpaths = {row[0] for row in self.conn.execute("SELECT source_relpath FROM blocks")}
        self.assertEqual(relpaths, {f"sessions/2026/08/17/rollout-2026-08-17T00-00-00-{SESSION}.jsonl"})
        self.assertTrue(aa.search_archive(self.config, "only ever seen compressed"))

    def test_the_viewer_opens_compressed_rollouts_and_hides_private_ones(self):
        plain = self.rollout(SESSION, "public", "opened in the viewer")
        page = transcript_page(SourceIndex("codex", plain), 1, 20)["items"]
        packed = self.compress(plain)
        self.compress(self.rollout(PRIVATE, "private", "not private yet"))
        private, self.config["excluded_workspaces"] = self.config["excluded_workspaces"], [str(self.root / "elsewhere")]
        self.capture("viewer")

        def titles():
            return {row["title"] for row in Registry(self.config).sessions("", "codex", False, "", 10)["sessions"]}

        self.assertEqual(titles(), {"opened in the viewer", "not private yet"})
        self.config["excluded_workspaces"] = private
        with mock.patch("privacy_filter.scan_transcript_workspaces", side_effect=AssertionError("read it again")):
            self.assertEqual(titles(), {"opened in the viewer"})
        index = SourceIndex("codex", packed)
        self.assertEqual(transcript_page(index, 1, 20)["items"], page)
        with mock.patch("transcript_model.open_transcript", side_effect=AssertionError("unpacked it again")):
            index.refresh()
            self.assertEqual(transcript_page(index, 1, 20)["items"], page)

    def test_unreadable_compressed_rollout_does_not_stop_the_others(self):
        self.config["excluded_workspaces"] = []
        broken = self.compress(self.rollout(PRIVATE, "public", "broken"))
        broken.write_bytes(broken.read_bytes()[:-9])
        self.compress(self.rollout(SESSION, "public", "still indexed"))
        _, stats, _ = self.capture("partial")
        self.assertEqual(stats["files_scanned"], 1)
        self.assertTrue(aa.search_archive(self.config, "still indexed"))


if __name__ == "__main__":
    unittest.main()
