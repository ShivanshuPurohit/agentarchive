"""Pi sessions use the existing capture and incremental search pipeline."""

import json
import pathlib
import tempfile
import unittest

import agent_archive as aa


class PiCaptureTests(unittest.TestCase):
    def test_capture_index_search_context_and_privacy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            config = aa.default_config(root / "state")
            for harness, source in config["sources"].items():
                source["root"] = str(root / harness)
            config["excluded_workspaces"] = [str(root / "private")]
            self.assertEqual(config["sources"]["pi"]["paths"], ["sessions"])
            sid = "11111111-1111-4111-8111-111111111111"
            relative = f"sessions/--project--/2026-01-01T00-00-00Z_{sid}.jsonl"
            path = root / "pi" / relative
            path.parent.mkdir(parents=True)
            rows = [
                {"type": "session", "id": sid, "cwd": str(root / "project")},
                {"type": "model_change", "provider": "openai-codex", "modelId": "test-model"},
                {"type": "message", "message": {"role": "user", "content": "piprompt"}},
                {"type": "message", "parentId": "entry-not-session", "message": {
                    "role": "assistant", "content": [
                        {"type": "thinking", "thinking": "pireason", "thinkingSignature": "OPAQUE"},
                        {"type": "toolCall", "name": "bash", "arguments": {"command": "picommand"}},
                    ]}},
                {"type": "message", "message": {"role": "toolResult", "toolName": "bash",
                    "content": [{"type": "text", "text": "pioutput"}]}},
                {"type": "compaction", "summary": "pisummary"},
                {"type": "custom_message", "content": "picustom"},
                {"type": "message", "message": {"role": "bashExecution", "command": "pishell", "output": "done"}},
            ]
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            (root / "pi/auth.json").write_text('{"apiKey":"EXCLUDED"}')
            private = path.with_name("private.jsonl")
            private.write_text(json.dumps({"type": "session", "cwd": str(root / "private")}) + "\n")
            stage = root / "stage"
            aa.ensure_private_tree(root / "state")
            aa.stage_sources(config, stage)
            captured = stage / "data/pi" / relative
            self.assertEqual(captured.read_bytes(), path.read_bytes())
            self.assertFalse((stage / "data/pi/auth.json").exists())
            self.assertFalse(captured.with_name("private.jsonl").exists())
            self.assertTrue(private.exists())
            conn = aa.connect_catalog(config)
            self.addCleanup(conn.close)
            aa.index_capture(config, conn, stage, "test", [])
            session = conn.execute("SELECT * FROM sessions WHERE harness='pi'").fetchone()
            self.assertEqual((session["session_id"], session["model"], session["first_prompt"]),
                             (sid, "test-model", "piprompt"))
            self.assertIsNone(session["parent_id"])
            self.assertEqual(json.loads(session["tool_counts_json"]), {"bash": 2})
            for needle in ("piprompt", "picommand", "pioutput", "pisummary", "picustom", "pishell"):
                hit = aa.search_archive(config, needle)[0]
                self.assertTrue(hit["hit_id"].startswith("i:pi:"))
                self.assertIn(needle, aa.indexed_context(config, hit["hit_id"]))
            self.assertEqual(aa.search_archive(config, "pireason", reasoning_only=True)[0]["harness"], "pi")
            self.assertEqual(aa.search_archive(config, sid)[0]["raw_path"], str(path.resolve()))
            self.assertEqual(aa.search_archive(config, "OPAQUE"), [])
            self.assertEqual(aa.index_capture(config, conn, stage, "unchanged", [])["files_scanned"], 0)
            with captured.open("a") as handle:
                handle.write(json.dumps({"message": {"role": "user", "content": "piappended"}}))
            aa.index_capture(config, conn, stage, "partial", [])
            self.assertEqual(aa.search_archive(config, "piappended"), [])
            with captured.open("a") as handle:
                handle.write("\n")
            aa.index_capture(config, conn, stage, "complete", [])
            self.assertEqual(len(aa.search_archive(config, "piappended")), 1)
