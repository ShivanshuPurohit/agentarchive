"""Tests for safe zero-loss pruning and duplicate/base64 indexing guards."""

import gzip
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

import agent_archive as aa
from agentarchive import maintenance, storage


class PruneAndDedupTests(unittest.TestCase):
    def make_env(self, root: pathlib.Path):
        config = aa.default_config(root / "state")
        config["legacy_indexes"] = []
        config["excluded_workspaces"] = []
        for harness, definition in config["sources"].items():
            definition["root"] = str(root / "live" / harness)
            pathlib.Path(definition["root"]).mkdir(parents=True, exist_ok=True)
        aa.ensure_private_tree(root / "state")
        return config

    def insert_block(self, conn, harness, sid, rel, lno, bi, role, kind, text):
        sha = aa.sha256_text(text)
        cur = conn.execute(
            "INSERT INTO blocks(harness,session_id,source_relpath,line_no,block_index,role,kind,text,text_sha256,capture_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,'c1')",
            (harness, sid, rel, lno, bi, role, kind, text, sha),
        )
        bid = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO blocks_fts(rowid,text,harness,session_id,source_relpath,line_no,block_id,role,kind,tool_name) "
            "VALUES(?,?,?,?,?,?,?,?,?,'')",
            (bid, text, harness, sid, rel, lno, bid, role, kind),
        )
        return bid

    def test_prune_removes_only_duplicates_mirrors_and_base64_preserving_unique_blocks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            config = self.make_env(root)
            conn = aa.connect_catalog(config)
            try:
                sid_codex = "11111111-1111-4111-8111-111111111111"
                sid_claude = "22222222-2222-4222-8222-222222222222"
                # 1. Codex same-session exact duplicate (compaction replay)
                keep_codex = self.insert_block(
                    conn, "codex", sid_codex, "sessions/2026/12/01/r.jsonl", 10, 0,
                    "tool", "custom_tool_call_output", "unique_codex_alpha_payload",
                )
                self.insert_block(
                    conn, "codex", sid_codex, "sessions/2026/12/01/r.jsonl", 200, 0,
                    "tool", "custom_tool_call_output", "unique_codex_alpha_payload",
                )
                # 2. Claude hook_inbox duplicate + unique hook_inbox block
                self.insert_block(
                    conn, "claude", sid_claude, f"claude/{sid_claude}/ts/transcript.jsonl", 1, 0,
                    "assistant", "text", "shared_claude_body_beta",
                )
                keep_claude = self.insert_block(
                    conn, "claude", sid_claude, f"projects/repo/{sid_claude}.jsonl", 1, 0,
                    "assistant", "text", "shared_claude_body_beta",
                )
                keep_hook_unique = self.insert_block(
                    conn, "claude", sid_claude, f"claude/{sid_claude}/ts/transcript.jsonl", 2, 0,
                    "assistant", "text", "only_in_hook_inbox_gamma",
                )
                # 3. Claude redundant same-line toolUseResult JSON mirror vs unique stderr
                self.insert_block(
                    conn, "claude", sid_claude, f"projects/repo/{sid_claude}.jsonl", 5, 0,
                    "user", "tool_result", "command_stdout_delta\nline2",
                )
                self.insert_block(
                    conn, "claude", sid_claude, f"projects/repo/{sid_claude}.jsonl", 5, 1,
                    "tool", "tool_result",
                    json.dumps({"result": {"stdout": "command_stdout_delta\nline2", "stderr": "", "interrupted": False}}),
                )
                self.insert_block(
                    conn, "claude", sid_claude, f"projects/repo/{sid_claude}.jsonl", 6, 0,
                    "user", "tool_result", "stdout_epsilon",
                )
                keep_unique_stderr = self.insert_block(
                    conn, "claude", sid_claude, f"projects/repo/{sid_claude}.jsonl", 6, 1,
                    "tool", "tool_result",
                    json.dumps({"result": {"stdout": "stdout_epsilon", "stderr": "distinct_stderr_zeta"}}),
                )
                # 4. Pure base64 PNG image dump (>8 KB)
                fake_b64 = "iVBORw0KGgoAAAANSUhEUgAA" + ("A" * 12000)
                self.insert_block(
                    conn, "claude", sid_claude, f"projects/repo/{sid_claude}.jsonl", 7, 0,
                    "user", "tool_result",
                    json.dumps({"content": [{"type": "image", "source": {"type": "base64", "data": fake_b64}}]}),
                )
                conn.commit()
            finally:
                conn.close()

            # Preview does not mutate.
            preview = maintenance.prune_archive(config, apply=False, skip_restic=True)
            self.assertFalse(preview["applied"])
            self.assertEqual(preview["catalog"]["same_session_duplicate_blocks"], 1)
            self.assertEqual(preview["catalog"]["hook_inbox_duplicate_blocks"], 1)
            self.assertEqual(preview["catalog"]["redundant_claude_tool_use_results"], 1)
            self.assertEqual(preview["catalog"]["base64_image_blocks"], 1)
            self.assertEqual(preview["catalog"]["total_blocks_to_delete"], 4)

            with mock.patch.object(storage, "restic", return_value=subprocess.CompletedProcess([], 0, "[]", "")):
                applied = maintenance.prune_archive(config, apply=True, skip_restic=True)
            self.assertTrue(applied["applied"])
            self.assertTrue(pathlib.Path(applied["receipt"]).is_file())

            conn = aa.connect_catalog_readonly(config)
            try:
                remaining_ids = {r[0] for r in conn.execute("SELECT block_id FROM blocks")}
                # Preferred canonical winners & all unique content survive with original block_ids.
                self.assertIn(keep_codex, remaining_ids)
                self.assertIn(keep_claude, remaining_ids)
                self.assertIn(keep_hook_unique, remaining_ids)
                self.assertIn(keep_unique_stderr, remaining_ids)
                self.assertEqual(len(remaining_ids), 6)
            finally:
                conn.close()

            # Every unique term remains searchable via FTS5.
            for needle in (
                "unique_codex_alpha_payload",
                "shared_claude_body_beta",
                "only_in_hook_inbox_gamma",
                "command_stdout_delta",
                "distinct_stderr_zeta",
            ):
                self.assertTrue(aa.search_archive(config, needle), f"lost searchable term: {needle}")
            self.assertEqual(aa.search_archive(config, "iVBORw0KGgoAAAANSUhEUgAA"), [])

    def test_prune_restic_protects_snapshot_holding_unique_deleted_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            config = self.make_env(root)
            state = root / "state"
            conn = aa.connect_catalog(config)
            try:
                snaps = [
                    {"id": "s1" + "0" * 62, "time": "2026-12-01T10:00:00Z", "tags": ["agentarchive", "local", "capture-c1"]},
                    {"id": "s2" + "0" * 62, "time": "2026-12-01T14:00:00Z", "tags": ["agentarchive", "local", "capture-c2"]},
                    {"id": "s3" + "0" * 62, "time": "2026-12-02T10:00:00Z", "tags": ["agentarchive", "local", "capture-c3"]},
                    {"id": "s4" + "0" * 62, "time": "2026-12-03T10:00:00Z", "tags": ["agentarchive", "local", "capture-c4"]},
                ]
                for idx, snap in enumerate(snaps, 1):
                    cid = f"c{idx}"
                    conn.execute(
                        "INSERT INTO captures(capture_id,started_utc,finished_utc,reason,status,restic_snapshot) "
                        "VALUES(?,?,?,'test','complete',?)",
                        (cid, snap["time"], snap["time"], snap["id"]),
                    )
                    (state / "manifests" / f"{cid}.jsonl.gz").write_bytes(gzip.compress(b"{}\n"))
                # Orphaned manifest from an already-gone snapshot c0.
                (state / "manifests" / "c0.jsonl.gz").write_bytes(gzip.compress(b"{}\n"))
                # File created at c1, deleted at c3 (not present on disk) -> s2 MUST be protected!
                conn.execute(
                    "INSERT INTO files(capture_id,harness,relpath,file_type,change_kind) VALUES('c1','codex','sessions/deleted.jsonl','file','new')"
                )
                conn.execute(
                    "INSERT INTO files(capture_id,harness,relpath,file_type,change_kind) VALUES('c3','codex','sessions/deleted.jsonl','file','deleted')"
                )
                # File compressed to .zst (deleted .jsonl at c3, present as .jsonl.zst) -> does NOT force keeping s1!
                conn.execute(
                    "INSERT INTO files(capture_id,harness,relpath,file_type,change_kind) VALUES('c1','codex','sessions/zst.jsonl','file','new')"
                )
                conn.execute(
                    "INSERT INTO files(capture_id,harness,relpath,file_type,change_kind) VALUES('c3','codex','sessions/zst.jsonl','file','deleted')"
                )
                conn.execute(
                    "INSERT INTO latest_files(harness,relpath,file_type,present,first_capture,last_capture) "
                    "VALUES('codex','sessions/zst.jsonl.zst','file',1,'c3','c4')"
                )
                conn.commit()
            finally:
                conn.close()

            listed = subprocess.CompletedProcess([], 0, json.dumps(snaps), "")
            with mock.patch.object(storage, "restic", return_value=listed):
                plan = maintenance.prune_archive(
                    config, apply=False, keep_last=1, keep_daily=1, keep_weekly=0, skip_catalog=True,
                )
            keep_prefixes = set(plan["restic"]["keep_ids"])
            forget_prefixes = set(plan["restic"]["forget_ids"])
            # s4 kept by keep_last=1; s2 promoted to keep to protect sessions/deleted.jsonl; s1 and s3 can be forgotten.
            self.assertIn(snaps[3]["id"][:12], keep_prefixes)
            self.assertIn(snaps[1]["id"][:12], keep_prefixes)
            self.assertIn(snaps[0]["id"][:12], forget_prefixes)
            self.assertIn(snaps[2]["id"][:12], forget_prefixes)
            self.assertEqual(len(plan["restic"]["protected_for_deleted_files"]), 1)
            self.assertEqual(plan["restic"]["protected_for_deleted_files"][0]["snapshot"], snaps[1]["id"])
            # Manifests for c0, c1, c3 are orphaned once s1 & s3 are forgotten; c2 & c4 stay.
            self.assertEqual(plan["artifacts"]["orphan_manifests_count"], 3)

    def test_indexing_skips_base64_media_redundant_tool_use_result_and_within_file_dupes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            config = self.make_env(root)
            conn = aa.connect_catalog(config)
            try:
                sid_c = "33333333-3333-4333-8333-333333333333"
                sid_x = "44444444-4444-4444-8444-444444444444"
                stage = root / "stage"
                claude_f = stage / "data/claude/projects/repo" / f"{sid_c}.jsonl"
                codex_f = stage / "data/codex/sessions/2026/12/12" / f"rollout-{sid_x}.jsonl"
                claude_f.parent.mkdir(parents=True)
                codex_f.parent.mkdir(parents=True)
                fake_b64 = "iVBORw0KGgoAAAANSUhEUgAA" + ("B" * 4000)
                claude_rows = [
                    {
                        "timestamp": "2026-12-12T00:00:00Z", "sessionId": sid_c, "cwd": "/pub",
                        "message": {"role": "user", "content": [{"type": "tool_result", "content": "same_stdout_needle"}]},
                        "toolUseResult": {"stdout": "same_stdout_needle", "stderr": "", "interrupted": False},
                    },
                    {
                        "timestamp": "2026-12-12T00:00:01Z", "sessionId": sid_c, "cwd": "/pub",
                        "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok_out"}]},
                        "toolUseResult": {"stdout": "ok_out", "stderr": "extra_stderr_needle"},
                    },
                    {
                        "timestamp": "2026-12-12T00:00:02Z", "sessionId": sid_c, "cwd": "/pub",
                        "message": {"role": "user", "content": [{"type": "tool_result", "content": [{"type": "image", "source": {"type": "base64", "data": fake_b64}}]}]},
                        "toolUseResult": {"file": {"base64": fake_b64}},
                    },
                ]
                claude_f.write_text("".join(json.dumps(r) + "\n" for r in claude_rows), encoding="utf-8")
                codex_rows = [
                    {"type": "response_item", "timestamp": "2026-12-12T00:00:00Z",
                     "payload": {"type": "custom_tool_call_output", "output": "compacted_output_needle"}},
                    {"type": "compacted", "timestamp": "2026-12-12T00:01:00Z",
                     "payload": {"replacement_history": [{"type": "custom_tool_call_output", "output": "compacted_output_needle"}]}},
                ]
                codex_f.write_text("".join(json.dumps(r) + "\n" for r in codex_rows), encoding="utf-8")
                aa.index_capture(config, conn, stage, "c1", [])
                claude_texts = [r[0] for r in conn.execute("SELECT text FROM blocks WHERE harness='claude'")]
                self.assertEqual(claude_texts.count("same_stdout_needle"), 1)
                self.assertIn("extra_stderr_needle", claude_texts)
                self.assertFalse(any("iVBORw0KGgo" in t for t in claude_texts))
                codex_texts = [r[0] for r in conn.execute("SELECT text FROM blocks WHERE harness='codex'")]
                self.assertEqual(codex_texts.count("compacted_output_needle"), 1)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
