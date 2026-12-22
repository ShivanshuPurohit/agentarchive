"""Muse sessions use the existing capture and incremental search pipeline."""

import datetime as dt
import json
import pathlib
import sqlite3
import tempfile
import unittest

import agent_archive as aa

BASE_US = int(dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc).timestamp() * 1_000_000)


def envelope(sequence, session_id, payload, payload_type="runtime.session"):
    return {
        "schema_version": 1,
        "id": f"event-{sequence}",
        "stream": {"kind": "session", "id": session_id},
        "sequence": sequence,
        "recorded_at": BASE_US + sequence * 1_000_000,
        "record_type": "event",
        "durability": "durable",
        "causation_id": None,
        "payload_type": payload_type,
        "payload_schema_version": 1,
        "payload": payload,
    }


def run(sequence, session_id, event):
    return envelope(sequence, session_id, {"kind": "run", "run_id": "run-1", "event": event})


class MuseCaptureTests(unittest.TestCase):
    def test_capture_index_search_context_and_privacy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            config = aa.default_config(root / "state")
            for harness, source in config["sources"].items():
                source["root"] = str(root / harness)
            config["excluded_workspaces"] = [str(root / "private")]
            self.assertTrue(config["sources"]["muse"]["root"].endswith(
                str(pathlib.Path("muse"))))
            self.assertEqual(config["sources"]["muse"]["paths"],
                             ["sessions", "tui-history.jsonl", "skills"])
            self.assertEqual(config["sources"]["muse"]["sqlite"], ["session-index.db"])
            project = str(root / "project")
            sid = "22222222-2222-4222-8222-222222222222"
            child = "33333333-3333-4333-8333-333333333333"
            relative = f"sessions/2026/01/01/{sid}/session.jsonl"
            path = root / "muse" / relative
            path.parent.mkdir(parents=True)
            rows = [
                {"retained_frame": {}, "children": [{"record_json": "museduplicate"}]},
                envelope(1, sid, {"kind": "metadata", "record": {
                    "workspace_root": project, "model_id": "test-model"}}),
                envelope(2, sid, {"kind": "route_facts", "record": {"cwd": project}}),
                run(3, sid, {"kind": "model_request_configured",
                             "base_instructions": "musesystemprompt"}),
                run(4, sid, {"kind": "started", "prompt": "museprompt"}),
                run(5, sid, {"kind": "reasoning_summary_delta", "text": "musedeltaonly"}),
                run(6, sid, {"kind": "reasoning_summary_committed", "text": "musereason"}),
                run(7, sid, {"kind": "reasoning_committed", "text": "",
                             "encrypted_content": "OPAQUECIPHER"}),
                run(8, sid, {"kind": "assistant_message_committed", "text": "museanswer"}),
                run(9, sid, {"kind": "assistant_tool_calls_committed", "tool_calls": [
                    {"id": "call-1", "call_id": "call-1", "name": "bash",
                     "args": json.dumps({"command": "musecommand"})}]}),
                run(10, sid, {"kind": "tool_result_batch_committed", "results": [
                    {"tool_call_id": "call-1", "tool_call_index": 0, "text": "museoutput"}]}),
                run(11, sid, {"kind": "model_completed", "model": "test-model", "usage": {
                    "input_tokens": 100, "output_tokens": 20, "cached_tokens": 40,
                    "cache_read_tokens": 40, "cache_write_tokens": 5,
                    "reasoning_tokens": 7}}),
                run(12, sid, {"kind": "inbox_item_queued",
                              "source": {"source": "user_steer"},
                              "payload": {"prompt": "musesteer"}, "body": "musesteer"}),
                run(13, sid, {"kind": "inbox_item_queued",
                              "source": {"source": "background_task_terminal"},
                              "body": "musenoise"}),
                envelope(14, sid, {"kind": "task", "run_id": "run-1", "task_id": "task-1",
                                   "event": {"kind": "output", "chunk": "musechunk"}}),
            ]
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            child_path = path.parent / "subagent" / child / "session.jsonl"
            child_path.parent.mkdir(parents=True)
            child_path.write_text("".join(json.dumps(row) + "\n" for row in [
                run(1, child, {"kind": "started", "prompt": "musechildprompt"}),
                run(2, child, {"kind": "assistant_message_committed",
                               "text": "musechildanswer"}),
            ]))
            approval_id = "44444444-4444-4444-8444-444444444444"
            approval = path.parent / "approval-review" / f"{approval_id}.jsonl"
            approval.parent.mkdir(parents=True)
            approval.write_text(json.dumps(run(
                1, approval_id, {"kind": "started", "prompt": "museapproval"})) + "\n")
            tool_out = path.parent / "tool-outputs" / "out.txt"
            tool_out.parent.mkdir(parents=True)
            tool_out.write_text("musetooloutfile")
            (root / "muse/tui-history.jsonl").write_text('"musehistory"\n')
            (root / "muse/runtime").mkdir(parents=True)
            (root / "muse/runtime/secret.txt").write_text("EXCLUDED")
            index_db = root / "muse/session-index.db"
            sqlite3.connect(index_db).executescript(
                "CREATE TABLE sessions(session_id TEXT);"
                f"INSERT INTO sessions VALUES('{sid}');")
            private_sid = "55555555-5555-4555-8555-555555555555"
            private_child = "66666666-6666-4666-8666-666666666666"
            private_path = (root / "muse/sessions/2026/01/01"
                            / private_sid / "session.jsonl")
            private_path.parent.mkdir(parents=True)
            private_path.write_text("".join(json.dumps(row) + "\n" for row in [
                envelope(1, private_sid, {"kind": "metadata", "record": {
                    "workspace_root": str(root / "private")}}),
                run(2, private_sid, {"kind": "started", "prompt": "museprivateprompt"}),
            ]))
            private_sub = private_path.parent / "subagent" / private_child / "session.jsonl"
            private_sub.parent.mkdir(parents=True)
            private_sub.write_text(json.dumps(run(
                1, private_child, {"kind": "started",
                                   "prompt": "museprivatechild"})) + "\n")
            private_out = private_path.parent / "tool-outputs" / "secret.txt"
            private_out.parent.mkdir(parents=True)
            private_out.write_text("museprivateoutput")
            stage = root / "stage"
            aa.ensure_private_tree(root / "state")
            aa.stage_sources(config, stage)
            captured = stage / "data/muse" / relative
            self.assertEqual(captured.read_bytes(), path.read_bytes())
            self.assertTrue((stage / "data/muse/tui-history.jsonl").exists())
            self.assertTrue((stage / "data/muse/sqlite_consistent"
                             / "session-index.db").exists())
            self.assertFalse((stage / "data/muse/runtime/secret.txt").exists())
            self.assertFalse((stage / "data/muse/sessions/2026/01/01"
                              / private_sid).exists())
            self.assertTrue(private_path.exists() and private_out.exists())
            conn = aa.connect_catalog(config)
            self.addCleanup(conn.close)
            aa.index_capture(config, conn, stage, "test", [])
            session = conn.execute(
                "SELECT * FROM sessions WHERE harness='muse' AND session_id=?",
                (sid,)).fetchone()
            self.assertEqual(
                (session["cwd"], session["model"], session["first_prompt"]),
                (project, "test-model", "museprompt"))
            self.assertTrue(session["started_utc"].startswith("2026-01-01"))
            self.assertEqual(json.loads(session["tool_counts_json"]), {"bash": 1})
            self.assertTrue(pathlib.Path(session["capsule_path"]).is_file())
            child_row = conn.execute(
                "SELECT * FROM sessions WHERE harness='muse' AND session_id=?",
                (child,)).fetchone()
            self.assertEqual(child_row["parent_id"], sid)
            self.assertIsNone(conn.execute(
                "SELECT * FROM sessions WHERE session_id=?",
                (approval_id,)).fetchone())
            usage = conn.execute(
                "SELECT * FROM usage WHERE harness='muse'").fetchone()
            self.assertEqual(
                (usage["input_tokens"], usage["cached_tokens"],
                 usage["cache_write_tokens"], usage["output_tokens"],
                 usage["reasoning_tokens"]),
                (100, 40, 5, 20, 7))
            for needle in ("museprompt", "musecommand", "museoutput",
                           "museanswer", "musesteer", "musechildanswer"):
                hit = aa.search_archive(config, needle)[0]
                self.assertTrue(hit["hit_id"].startswith("i:muse:"))
                self.assertIn(needle, aa.indexed_context(config, hit["hit_id"]))
            self.assertEqual(
                aa.search_archive(config, "musereason", reasoning_only=True)[0]["harness"],
                "muse")
            self.assertEqual(aa.search_archive(config, sid)[0]["raw_path"],
                             str(path.resolve()))
            for needle in ("OPAQUECIPHER", "museduplicate", "musedeltaonly",
                           "musesystemprompt", "musenoise", "musechunk",
                           "museapproval", "museprivateprompt", "museprivatechild"):
                self.assertEqual(aa.search_archive(config, needle), [], needle)
            self.assertEqual(
                aa.index_capture(config, conn, stage, "unchanged", [])["files_scanned"], 0)
            with captured.open("a") as handle:
                handle.write(json.dumps(run(15, sid, {
                    "kind": "started", "prompt": "museappended"})))
            aa.index_capture(config, conn, stage, "partial", [])
            self.assertEqual(aa.search_archive(config, "museappended"), [])
            with captured.open("a") as handle:
                handle.write("\n")
            aa.index_capture(config, conn, stage, "complete", [])
            self.assertEqual(len(aa.search_archive(config, "museappended")), 1)
