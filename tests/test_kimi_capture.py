"""Kimi wire logs use the existing capture and incremental search pipeline."""

import json
import pathlib
import tempfile
import unittest

import agent_archive as aa


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def prompt(agent, text, time=1000):
    return {"type": "turn.prompt", "agentId": agent, "input": [{"type": "text", "text": text}],
            "origin": {"kind": "user"}, "time": time}


def part(agent, event_type, value, time):
    event = {"type": event_type}
    if event_type == "content.part":
        event["part"] = value
    else:
        event.update(value)
    return {"type": "context.append_loop_event", "agentId": agent, "event": event, "time": time}


class KimiCaptureTests(unittest.TestCase):
    def config(self, root):
        config = aa.default_config(root / "state")
        for harness, source in config["sources"].items():
            source["root"] = str(root / harness)
        config["excluded_workspaces"] = [str(root / "private")]
        aa.ensure_private_tree(root / "state")
        return config

    def test_current_capture_index_search_context_usage_and_privacy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            config = self.config(root)
            project = str(root / "project")
            sid = "11111111-1111-4111-8111-111111111111"
            relative = f"sessions/wd_project/session_{sid}/agents/main/wire.jsonl"
            path = root / "kimi" / relative
            session_dir = path.parents[2]
            session_dir.mkdir(parents=True)
            (session_dir / "state.json").write_text(json.dumps({
                "id": f"session_{sid}", "version": 2, "cwd": project,
                "agents": {"main": {"type": "main"}, "agent-0": {"type": "sub", "parentAgentId": "main"}},
            }))
            rows = [
                {"type": "metadata", "protocol_version": "1.5", "created_at": 1},
                {"type": "profile.bind", "agentId": "main", "modelAlias": "test-model",
                 "environmentDisclosure": {"cwd": project}, "systemPrompt": "kimiSystemPrompt", "time": 2},
                prompt("main", "kimiprompt"),
                {"type": "context.append_message", "agentId": "main", "message": {
                    "role": "user", "content": [{"type": "text", "text": "kimiprompt"}]}, "time": 1001},
                part("main", "content.part", {"type": "think", "think": "kimireason"}, 2000),
                part("main", "content.part", {"type": "text", "text": "kimianswer"}, 3000),
                part("main", "tool.call", {"name": "Bash", "args": {"command": "kimicommand"},
                                           "toolCallId": "call-1"}, 4000),
                part("main", "tool.result", {"toolCallId": "call-1", "result": {"output": "kimioutput"}}, 5000),
                {"type": "usage.record", "agentId": "main", "model": "test-model",
                 "usage": {"inputOther": 100, "inputCacheRead": 40, "inputCacheCreation": 5, "output": 20},
                 "time": 6000},
            ]
            write_jsonl(path, rows)
            child_relative = f"sessions/wd_project/session_{sid}/agents/agent-0/wire.jsonl"
            write_jsonl(root / "kimi" / child_relative, [
                {"type": "metadata", "protocol_version": "1.5", "created_at": 10},
                prompt("agent-0", "kimichildprompt", 1100),
                part("agent-0", "content.part", {"type": "text", "text": "kimichildanswer"}, 1200),
            ])
            (root / "kimi/config.json").write_text('{"apiKey":"EXCLUDED"}')

            private_sid = "55555555-5555-4555-8555-555555555555"
            private_dir = root / "kimi/sessions/wd_private" / f"session_{private_sid}"
            private_dir.mkdir(parents=True)
            (private_dir / "state.json").write_text(json.dumps({"cwd": str(root / "private")}))
            write_jsonl(private_dir / "agents/main/wire.jsonl", [prompt("main", "kimprivateprompt")])
            write_jsonl(private_dir / "agents/agent-0/wire.jsonl", [prompt("agent-0", "kimprivatechild")])
            (private_dir / "agents/main/plans").mkdir(parents=True)
            (private_dir / "agents/main/plans/private.md").write_text("kimprivateplan")
            (private_dir / "agents/main/tasks/task").mkdir(parents=True)
            (private_dir / "agents/main/tasks/task/output.log").write_text("kimprivatetask")

            stage = root / "stage"
            warnings = aa.stage_sources(config, stage)
            captured = stage / "data/kimi" / relative
            self.assertEqual(captured.read_bytes(), path.read_bytes())
            self.assertFalse((stage / "data/kimi/config.json").exists())
            self.assertFalse((stage / "data/kimi/sessions/wd_private" / f"session_{private_sid}").exists())
            self.assertTrue((private_dir / "agents/main/wire.jsonl").exists())
            self.assertTrue(any("kimi=1" in item for item in warnings))

            conn = aa.connect_catalog(config)
            self.addCleanup(conn.close)
            aa.index_capture(config, conn, stage, "test", [])
            session = conn.execute(
                "SELECT * FROM sessions WHERE harness='kimi' AND session_id=?", (sid,)).fetchone()
            self.assertEqual((session["cwd"], session["model"], session["first_prompt"]),
                             (project, "test-model", "kimiprompt"))
            self.assertEqual(json.loads(session["tool_counts_json"]), {"Bash": 1})
            self.assertTrue(pathlib.Path(session["capsule_path"]).is_file())
            child = conn.execute(
                "SELECT * FROM sessions WHERE harness='kimi' AND session_id=?", (f"{sid}--agent-0",)).fetchone()
            self.assertEqual((child["parent_id"], child["root_id"]), (sid, sid))
            usage = conn.execute("SELECT * FROM usage WHERE harness='kimi'").fetchone()
            self.assertEqual((usage["input_tokens"], usage["cached_tokens"],
                              usage["cache_write_tokens"], usage["output_tokens"], usage["reasoning_tokens"]),
                             (100, 40, 5, 20, None))
            for needle in ("kimiprompt", "kimicommand", "kimioutput", "kimianswer", "kimichildanswer"):
                hits = aa.search_archive(config, needle)
                self.assertEqual(len(hits), 1, needle)
                self.assertTrue(hits[0]["hit_id"].startswith("i:kimi:"))
                self.assertIn(needle, aa.indexed_context(config, hits[0]["hit_id"]))
            self.assertEqual(aa.search_archive(config, "kimireason", reasoning_only=True)[0]["harness"], "kimi")
            self.assertEqual(aa.search_archive(config, sid)[0]["raw_path"], str(path.resolve()))
            for needle in ("kimiSystemPrompt", "kimprivateprompt", "kimprivatechild",
                           "kimprivateplan", "kimprivatetask", "EXCLUDED"):
                self.assertEqual(aa.search_archive(config, needle), [], needle)

            self.assertEqual(aa.index_capture(config, conn, stage, "unchanged", [])["files_scanned"], 0)
            with captured.open("a") as handle:
                handle.write(json.dumps(prompt("main", "kimiappended", 7000)))
            aa.index_capture(config, conn, stage, "partial", [])
            self.assertEqual(aa.search_archive(config, "kimiappended"), [])
            with captured.open("a") as handle:
                handle.write("\n")
            aa.index_capture(config, conn, stage, "complete", [])
            self.assertEqual(len(aa.search_archive(config, "kimiappended")), 1)

    def test_imported_protocol_indexes_legacy_tool_calls_without_mirror_prompts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            config = self.config(root)
            sid = "22222222-2222-4222-8222-222222222222"
            relative = f"sessions/wd_legacy/ses_{sid}/agents/main/wire.jsonl"
            path = root / "kimi" / relative
            path.parents[2].mkdir(parents=True)
            path.parents[2].joinpath("state.json").write_text(json.dumps({"cwd": str(root / "legacy")}))
            write_jsonl(path, [
                {"type": "metadata", "protocol_version": "1.0", "created_at": 1},
                prompt("main", "kimilegacyprompt"),
                {"type": "context.append_message", "message": {
                    "role": "user", "content": [{"type": "text", "text": "kimilegacyprompt"}]}, "time": 1001},
                {"type": "context.append_message", "message": {
                    "role": "assistant", "content": [{"type": "text", "text": "kimilegacyanswer"}],
                    "toolCalls": [{"type": "function", "function": {
                        "name": "Bash", "arguments": '{"command":"kimilegacycommand"}'}}]}, "time": 2000},
                {"type": "context.append_message", "message": {
                    "role": "tool", "content": [{"type": "text", "text": "kimilegacyoutput"}],
                    "toolCallId": "call-legacy"}, "time": 3000},
            ])
            stage = root / "stage"
            aa.stage_sources(config, stage)
            conn = aa.connect_catalog(config)
            self.addCleanup(conn.close)
            aa.index_capture(config, conn, stage, "test", [])
            session = conn.execute("SELECT * FROM sessions WHERE harness='kimi'").fetchone()
            self.assertEqual(session["first_prompt"], "kimilegacyprompt")
            self.assertEqual(json.loads(session["tool_counts_json"]), {"Bash": 1})
            for needle in ("kimilegacyprompt", "kimilegacyanswer", "kimilegacycommand", "kimilegacyoutput"):
                self.assertEqual(len(aa.search_archive(config, needle)), 1, needle)


if __name__ == "__main__":
    unittest.main()
