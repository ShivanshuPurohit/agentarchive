"""Google Antigravity (app and CLI `agy`) capture, indexing, privacy, usage, and viewer tests."""

import base64
import json
import pathlib
import sqlite3
import tempfile
import unittest

import agent_archive as aa
from transcript_media import load_asset
from transcript_model import SourceIndex, transcript_page
from transcript_viewer import Registry

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def write_jsonl(path: pathlib.Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def write_summaries_db(db_path: pathlib.Path, rows) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT "",
                workspace_uris TEXT NOT NULL DEFAULT "[]",
                parent_conversation_id TEXT NOT NULL DEFAULT "",
                agent_name TEXT NOT NULL DEFAULT "",
                nesting_depth INTEGER NOT NULL DEFAULT 0,
                last_modified_time TEXT NOT NULL DEFAULT "",
                app_data_dir TEXT NOT NULL DEFAULT ""
            );
            CREATE VIRTUAL TABLE conversations_fts USING fts5(
                conversation_id UNINDEXED,
                title,
                user_body,
                agent_body
            );
            CREATE TABLE conversation_parents (
                conversation_id TEXT PRIMARY KEY,
                parent_id TEXT NOT NULL
            );
            """
        )
        for row in rows:
            conn.execute(
                "INSERT INTO conversation_summaries VALUES(?,?,?,?,?,?,?,?)",
                (
                    row["id"],
                    row.get("title", ""),
                    json.dumps(row.get("uris", [])),
                    row.get("parent", ""),
                    row.get("agent", ""),
                    row.get("depth", 0),
                    row.get("updated", "2026-11-19T18:30:00Z"),
                    row.get("surface", ""),
                ),
            )
            conn.execute(
                "INSERT INTO conversations_fts VALUES(?,?,?,?)",
                (row["id"], row.get("title", ""), row.get("user_body", ""), row.get("agent_body", "")),
            )
            if row.get("parent"):
                conn.execute("INSERT INTO conversation_parents VALUES(?,?)", (row["id"], row["parent"]))
        conn.commit()
    finally:
        conn.close()


class AntigravityCaptureTests(unittest.TestCase):
    def make_config(self, root: pathlib.Path):
        config = aa.default_config(root / "state")
        for harness, source in config["sources"].items():
            source["root"] = str(root / harness)
        config["excluded_workspaces"] = [str(root / "private")]
        aa.ensure_private_tree(root / "state")
        return config

    def test_app_and_cli_capture_index_search_usage_privacy_and_viewer(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            config = self.make_config(root)
            ag_root = root / "antigravity"
            project = root / "project"
            private = root / "private"

            # Verify default config covers both surfaces and excludes credentials/conversations.
            defaults = aa.default_config(root / "defaults-state")["sources"]["antigravity"]
            self.assertIn("antigravity/brain", defaults["paths"])
            self.assertIn("antigravity-cli/brain", defaults["paths"])
            self.assertIn("antigravity/conversation_summaries.db", defaults["sqlite"])
            self.assertIn("antigravity-cli/conversation_summaries.db", defaults["sqlite"])

            app_sid = "11111111-1111-4111-8111-111111111111"
            sub_sid = "22222222-2222-4222-8222-222222222222"
            cli_sid = "33333333-3333-4333-8333-333333333333"
            priv_sid = "44444444-4444-4444-8444-444444444444"
            priv_sub = "55555555-5555-4555-8555-555555555555"

            # 1. Antigravity App main conversation + subagent + uploaded image + compact/chunk mirrors
            app_dir = ag_root / "antigravity" / "brain" / app_sid
            app_img = app_dir / ".user_uploaded" / "shot.png"
            app_img.parent.mkdir(parents=True)
            app_img.write_bytes(PNG_1X1)
            app_rows = [
                {
                    "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
                    "created_at": "2026-11-19T18:20:00Z",
                    "content": (
                        "<USER_REQUEST>\nAudit agyappprompt thoroughly.\n</USER_REQUEST>\n"
                        "<ADDITIONAL_METADATA>\nThe current local time is: 2026-11-19.\n</ADDITIONAL_METADATA>\n"
                        "<USER_SETTINGS_CHANGE>\nSettingChangedBoilerplate\n</USER_SETTINGS_CHANGE>"
                    ),
                    "media": [{"mime_type": "image/png", "uri": str(app_img)}],
                },
                {
                    "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                    "created_at": "2026-11-19T18:20:01Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 120,
                    "thinking": "Full untruncated agyappthought reasoning across multiple paragraphs.",
                    "tool_calls": [
                        {"name": "run_command", "args": {"CommandLine": "echo agyappcmd", "toolSummary": "Run check"}},
                        {"name": "read_file", "args": {"Path": "/example/missing.py"}},
                    ],
                },
                {
                    "step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
                    "created_at": "2026-11-19T18:20:02Z",
                    "content": "Command exited with code 0.\n\nCommand output:\nagyappoutput",
                },
                {
                    "step_index": 3, "source": "MODEL", "type": "GENERIC", "status": "ERROR",
                    "created_at": "2026-11-19T18:20:03Z",
                    "content": "Encountered error in step execution: agyapperror",
                    "error": "agyapperror",
                },
                {
                    "step_index": 4, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
                    "created_at": "2026-11-19T18:20:03.5Z",
                    "content": (
                        "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                        f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-19T18:20:03Z sender={sub_sid} "
                        "priority=MESSAGE_PRIORITY_NORMAL content=Subagent completed agyreplymsg\n</SYSTEM_MESSAGE>"
                    ),
                },
                {
                    "step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                    "created_at": "2026-11-19T18:20:04Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 400, "cache_read_tokens": 1000, "output_tokens": 80,
                    "thinking": "Second step agyappthought2 verifying the final reply.",
                    "content": "Final agyappanswer ready.",
                },
            ]
            app_full = app_dir / ".system_generated/logs/transcript_full.jsonl"
            write_jsonl(app_full, app_rows)
            # Compact truncated copy and chunk copy MUST NOT be indexed.
            write_jsonl(
                app_dir / ".system_generated/logs/transcript.jsonl",
                [{"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                  "thinking": "COMPACTMIRRORONLY", "truncated_fields": ["thinking"]}],
            )
            write_jsonl(
                app_dir / ".system_generated/logs/chunks/transcript_full/00000000.jsonl",
                [{"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                  "thinking": "CHUNKMIRRORONLY"}],
            )
            (ag_root / "antigravity/annotations").mkdir(parents=True)
            (ag_root / "antigravity/annotations" / f"{app_sid}.pbtxt").write_text(
                'title:"App Audit Session" permission_preset:AGENT_PERMISSION_PRESET_AUTO\n',
                encoding="utf-8",
            )
            sub_desc = app_dir / ".system_generated/subagents" / f"{sub_sid}.json"
            sub_desc.parent.mkdir(parents=True, exist_ok=True)
            sub_desc.write_text(json.dumps({
                "conversationId": sub_sid,
                "subagentDescriptor": {"typeName": "research", "role": "Trace Researcher"},
                "workspaceUris": [project.as_uri()],
            }))

            sub_full = ag_root / "antigravity/brain" / sub_sid / ".system_generated/logs/transcript_full.jsonl"
            write_jsonl(sub_full, [
                {
                    "step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
                    "created_at": "2026-11-19T18:21:00Z",
                    "content": (
                        "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                        f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-19T18:21:00Z sender={app_sid} "
                        "priority=MESSAGE_PRIORITY_HIGH content=Investigate agysubtask\n</SYSTEM_MESSAGE>"
                    ),
                },
                {
                    "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                    "created_at": "2026-11-19T18:21:01Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 500, "cache_read_tokens": 200, "output_tokens": 50,
                    "thinking": "Subagent agysubthought",
                    "content": "Subagent agysubanswer",
                },
            ])

            # 2. Antigravity CLI (`agy`) conversation + history.jsonl
            cli_full = ag_root / "antigravity-cli/brain" / cli_sid / ".system_generated/logs/transcript_full.jsonl"
            write_jsonl(cli_full, [
                {
                    "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
                    "created_at": "2026-11-19T18:25:00Z",
                    "content": "<USER_REQUEST>\nInvestigate agycliunique\n</USER_REQUEST>",
                },
                {
                    "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                    "created_at": "2026-11-19T18:25:02Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 250, "cache_read_tokens": 50, "output_tokens": 40,
                    "thinking": "CLI agyclithought summary",
                    "content": "CLI agyclianswer",
                },
            ])
            # Excluded workspace descendant and multi-workspace fail-closed checks
            priv_desc = root / "private/nested/project"
            mixed_sid = "66666666-6666-4666-8666-666666666666"
            write_jsonl(
                ag_root / "antigravity-cli/brain" / mixed_sid / ".system_generated/logs/transcript_full.jsonl",
                [{"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
                  "content": "AGYMIXEDPRIVATE"}],
            )
            write_jsonl(ag_root / "antigravity-cli/history.jsonl", [
                {"display": "public prompt", "workspace": str(project), "conversationId": cli_sid},
                {"display": "AGYPRIVATEHISTORY", "workspace": str(priv_desc), "conversationId": priv_sid},
                {"display": "AGYMIXEDHISTORY", "workspace": str(priv_desc), "conversationId": mixed_sid},
            ])

            # 3. Excluded workspace conversation + child subagent (without its own workspace URI)
            priv_dir = ag_root / "antigravity/brain" / priv_sid
            write_jsonl(priv_dir / ".system_generated/logs/transcript_full.jsonl", [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
                 "created_at": "2026-11-19T18:26:00Z", "content": "AGYPRIVATEPROMPT"},
            ])
            (priv_dir / "scratch").mkdir(parents=True)
            (priv_dir / "scratch/notes.txt").write_text("AGYPRIVATESCRATCH")
            (ag_root / "antigravity/annotations" / f"{priv_sid}.pbtxt").write_text('title:"AGYPRIVATETITLE"\n')
            priv_sub_desc = priv_dir / ".system_generated/subagents" / f"{priv_sub}.json"
            priv_sub_desc.parent.mkdir(parents=True, exist_ok=True)
            priv_sub_desc.write_text(json.dumps({"conversationId": priv_sub}))
            write_jsonl(
                ag_root / "antigravity/brain" / priv_sub / ".system_generated/logs/transcript_full.jsonl",
                [{"step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
                  "content": "AGYPRIVATECHILD"}],
            )

            # Summary SQLite databases (live)
            write_summaries_db(
                ag_root / "antigravity/conversation_summaries.db",
                [
                    {"id": app_sid, "title": "App DB Title", "uris": [project.as_uri()],
                     "user_body": "public app", "agent_body": "ok", "surface": "antigravity"},
                    {"id": sub_sid, "title": "", "uris": [project.as_uri()], "parent": app_sid,
                     "agent": "research", "depth": 1, "surface": "antigravity"},
                    {"id": priv_sid, "title": "AGYPRIVATETITLE", "uris": [private.as_uri()],
                     "user_body": "AGYPRIVATEFTSBODY", "agent_body": "secret", "surface": "antigravity"},
                    {"id": priv_sub, "title": "", "uris": [], "parent": priv_sid,
                     "user_body": "AGYPRIVATECHILDFTS", "surface": "antigravity"},
                ],
            )
            write_summaries_db(
                ag_root / "antigravity-cli/conversation_summaries.db",
                [
                    {"id": cli_sid, "title": "CLI Session Title", "uris": [project.as_uri()],
                     "user_body": "public cli", "surface": "antigravity-cli"},
                    {"id": mixed_sid, "title": "AGYMIXEDTITLE", "uris": [project.as_uri()],
                     "user_body": "AGYMIXEDFTS", "surface": "antigravity-cli"},
                ],
            )

            # Sensitive files that must never be staged
            (ag_root / "oauth_creds.json").write_text('{"refresh_token":"AGYSECRETTOKEN"}')
            (ag_root / "antigravity/conversations").mkdir(parents=True)
            (ag_root / "antigravity/conversations" / f"{app_sid}.db").write_bytes(b"BINARYDB")

            # Stage and verify exclusions
            stage = root / "stage"
            warnings = aa.stage_sources(config, stage)
            self.assertTrue(any("antigravity=" in w for w in warnings), warnings)
            self.assertFalse((stage / "data/antigravity/oauth_creds.json").exists())
            self.assertFalse((stage / "data/antigravity/antigravity/conversations").exists())
            self.assertFalse((stage / "data/antigravity/antigravity/brain" / priv_sid).exists())
            self.assertFalse((stage / "data/antigravity/antigravity/brain" / priv_sub).exists())
            self.assertFalse((stage / "data/antigravity/antigravity-cli/brain" / mixed_sid).exists())
            self.assertFalse((stage / "data/antigravity/antigravity/annotations" / f"{priv_sid}.pbtxt").exists())
            # Live files remain untouched
            self.assertTrue((priv_dir / "scratch/notes.txt").exists())
            # Staged conversation_summaries.db must have private rows and FTS purged
            staged_db = stage / "data/antigravity/sqlite_consistent/antigravity/conversation_summaries.db"
            self.assertTrue(staged_db.is_file())
            self.assertNotIn(b"AGYPRIVATEFTSBODY", staged_db.read_bytes())
            self.assertNotIn(b"AGYPRIVATETITLE", staged_db.read_bytes())
            self.assertNotIn(b"AGYPRIVATECHILDFTS", staged_db.read_bytes())
            staged_cli_db = stage / "data/antigravity/sqlite_consistent/antigravity-cli/conversation_summaries.db"
            self.assertNotIn(b"AGYMIXEDFTS", staged_cli_db.read_bytes())
            # Staged history.jsonl must exclude private workspace entries
            staged_hist = (stage / "data/antigravity/antigravity-cli/history.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("AGYPRIVATEHISTORY", staged_hist)
            self.assertNotIn("AGYMIXEDHISTORY", staged_hist)
            self.assertIn("public prompt", staged_hist)

            # Index capture
            conn = aa.connect_catalog(config)
            self.addCleanup(conn.close)
            aa.index_capture(config, conn, stage, "test-1", [])

            # Verify sessions metadata across App, Subagent, and CLI
            app_session = conn.execute(
                "SELECT * FROM sessions WHERE harness='antigravity' AND session_id=?", (app_sid,)
            ).fetchone()
            self.assertEqual(
                (app_session["parent_id"], app_session["cwd"], app_session["model"], app_session["first_prompt"]),
                (None, str(project), "gemini-4-neon-xhigh", "Audit agyappprompt thoroughly."),
            )
            self.assertEqual(json.loads(app_session["tool_counts_json"]), {"read_file": 1, "run_command": 1})
            self.assertTrue(pathlib.Path(app_session["capsule_path"]).is_file())

            sub_session = conn.execute(
                "SELECT * FROM sessions WHERE harness='antigravity' AND session_id=?", (sub_sid,)
            ).fetchone()
            self.assertEqual((sub_session["parent_id"], sub_session["root_id"], sub_session["cwd"]),
                             (app_sid, app_sid, str(project)))

            cli_session = conn.execute(
                "SELECT * FROM sessions WHERE harness='antigravity' AND session_id=?", (cli_sid,)
            ).fetchone()
            self.assertEqual((cli_session["cwd"], cli_session["model"], cli_session["first_prompt"]),
                             (str(project), "gemini-4-neon-xhigh", "Investigate agycliunique"))

            # Verify usage receipts: uncached input_tokens + cache_read_tokens = total input_tokens
            usage_rows = [
                tuple(r) for r in conn.execute(
                    "SELECT session_id, identity, model, input_tokens, cached_tokens, cache_write_tokens, "
                    "output_tokens, reasoning_tokens FROM usage WHERE harness='antigravity' "
                    "ORDER BY session_id, line_no"
                )
            ]
            self.assertEqual(usage_rows, [
                (app_sid, "step:1", "gemini-4-neon-xhigh", 1000, 0, None, 120, None),
                (app_sid, "step:5", "gemini-4-neon-xhigh", 1400, 1000, None, 80, None),
                (sub_sid, "step:1", "gemini-4-neon-xhigh", 700, 200, None, 50, None),
                (cli_sid, "step:1", "gemini-4-neon-xhigh", 300, 50, None, 40, None),
            ])

            # Search + reasoning + context + exact session ID lookup
            for needle in (
                "agyappprompt", "agyappcmd", "agyappoutput", "agyapperror", "agyappanswer",
                "agysubtask", "agysubanswer", "agycliunique", "agyclianswer",
            ):
                hits = aa.search_archive(config, needle)
                self.assertEqual(len(hits), 1, needle)
                self.assertTrue(hits[0]["hit_id"].startswith("i:antigravity:"), hits[0])
                self.assertIn(needle, aa.indexed_context(config, hits[0]["hit_id"]))

            for thought in ("agyappthought", "agyappthought2", "agysubthought", "agyclithought"):
                hits = aa.search_archive(config, thought, reasoning_only=True)
                self.assertEqual(len(hits), 1, thought)
                self.assertEqual(hits[0]["harness"], "antigravity")

            self.assertEqual(aa.search_archive(config, app_sid)[0]["raw_path"], str(app_full.resolve()))
            self.assertEqual(aa.search_archive(config, cli_sid)[0]["raw_path"], str(cli_full.resolve()))
            self.assertIn("agyappprompt", aa.indexed_context(config, f"{app_full.resolve()}:1"))

            # Mirrors, boilerplate, and excluded private content must never appear
            for forbidden in (
                "COMPACTMIRRORONLY", "CHUNKMIRRORONLY", "SettingChangedBoilerplate",
                "AGYPRIVATEPROMPT", "AGYPRIVATECHILD", "AGYPRIVATESCRATCH",
                "AGYPRIVATETITLE", "AGYPRIVATEHISTORY", "AGYSECRETTOKEN",
                "AGYMIXEDPRIVATE", "AGYMIXEDHISTORY", "AGYMIXEDTITLE",
            ):
                self.assertEqual(aa.search_archive(config, forbidden), [], forbidden)

            # Incremental resume and partial trailing line safety
            self.assertEqual(aa.index_capture(config, conn, stage, "unchanged", [])["files_scanned"], 0)
            captured_cli = stage / "data/antigravity/antigravity-cli/brain" / cli_sid / ".system_generated/logs/transcript_full.jsonl"
            with captured_cli.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
                    "created_at": "2026-11-19T18:26:00Z", "content": "agycliappended",
                }))
            aa.index_capture(config, conn, stage, "partial", [])
            self.assertEqual(aa.search_archive(config, "agycliappended"), [])
            with captured_cli.open("a", encoding="utf-8") as handle:
                handle.write("\n")
            aa.index_capture(config, conn, stage, "complete", [])
            self.assertEqual(len(aa.search_archive(config, "agycliappended")), 1)

            # START_HERE includes Antigravity count
            aa.render_start_here(config, conn)
            start_here = (root / "state/START_HERE.md").read_text(encoding="utf-8")
            self.assertIn("Antigravity sessions indexed: **3**", start_here)

            # Viewer: Registry, transcript_page, thinking blocks, tool pairing, media, and usage
            registry = Registry(config)
            top_sessions = registry.sessions("", "antigravity", False, "", 20)["sessions"]
            self.assertEqual({s["session_id"] for s in top_sessions}, {app_sid, cli_sid})
            app_entry = next(s for s in top_sessions if s["session_id"] == app_sid)
            self.assertEqual(app_entry["title"], "App Audit Session")
            self.assertEqual(app_entry["project"], str(project))
            all_sessions = registry.sessions("", "antigravity", True, "", 20)["sessions"]
            self.assertEqual({s["session_id"] for s in all_sessions}, {app_sid, sub_sid, cli_sid})
            sub_entry = next(s for s in all_sessions if s["session_id"] == sub_sid)
            self.assertEqual((sub_entry["kind"], sub_entry["parent_session_id"]), ("subagent", app_sid))

            index = SourceIndex("antigravity", app_full)
            page = transcript_page(index, 1, 30)
            self.assertEqual(page["title"], "App Audit Session")
            self.assertEqual(page["cwd"], str(project))
            self.assertEqual(page["model"], "gemini-4-neon-xhigh")
            reasonings = [item for item in page["items"] if item["kind"] == "reasoning"]
            self.assertEqual(len(reasonings), 2)
            self.assertIn("agyappthought", reasonings[0]["text_preview"])
            self.assertIn("agyappthought2", reasonings[1]["text_preview"])
            tools = [item for item in page["items"] if item["kind"] == "tool"]
            self.assertEqual(len(tools), 2)
            self.assertEqual((tools[0]["tool_name"], tools[0]["status"]), ("run_command", "success"))
            self.assertEqual(len(tools[0]["components"]), 2)
            self.assertEqual((tools[1]["tool_name"], tools[1]["status"]), ("read_file", "error"))
            self.assertEqual(len(tools[1]["components"]), 2)
            # Media from .user_uploaded is served cleanly via load_asset
            attachments = [item for item in page["items"] if item["kind"] == "attachment"]
            self.assertEqual(len(attachments), 1)
            mime, raw_bytes = load_asset(config, index, attachments[0]["line"], attachments[0]["index"], 0)
            self.assertEqual((mime, raw_bytes), ("image/png", PNG_1X1))
            # Turn usage aggregates both PLANNER_RESPONSE calls accurately
            usage_view = index.usage.public(1)
            self.assertEqual(len(usage_view["turns"]), 1)
            self.assertEqual(usage_view["selected"]["steps"], 2)
            self.assertEqual(usage_view["selected"]["tool_calls"], 2)
            self.assertEqual(usage_view["selected"]["totals"]["input"], 2400)
            self.assertEqual(usage_view["selected"]["totals"]["cached"], 1000)
            self.assertEqual(usage_view["selected"]["totals"]["uncached"], 1400)
            self.assertEqual(usage_view["selected"]["totals"]["output"], 200)

            # Adding project to excluded_workspaces later purges parent, subagent, CLI, usage, and viewer access
            config["excluded_workspaces"].append(str(project))
            self.assertEqual(aa.purge_excluded_sessions(config, conn), 3)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions WHERE harness='antigravity'").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM usage WHERE harness='antigravity'").fetchone()[0], 0)
            self.assertEqual(aa.search_archive(config, "agyappthought", reasoning_only=True), [])
            self.assertEqual(Registry(config).sessions("", "antigravity", True, "", 20)["sessions"], [])

    def test_missing_cache_read_tokens_stays_null(self):
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "transcript_full.jsonl"
            write_jsonl(path, [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
                 "created_at": "2026-11-19T18:00:00Z", "content": "hello"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                 "created_at": "2026-11-19T18:00:01Z", "model": "gemini-test",
                 "input_tokens": 100, "output_tokens": 25, "content": "hi"},
            ])
            index = SourceIndex("antigravity", path)
            data = index.usage.public(1)
            self.assertEqual(len(data["steps"]), 1)
            self.assertIsNone(data["steps"][0]["input"])
            self.assertIsNone(data["steps"][0]["cached"])
            self.assertEqual(data["steps"][0]["output"], 25)


if __name__ == "__main__":
    unittest.main()
