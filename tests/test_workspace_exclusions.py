import contextlib
import io
import json
import pathlib
import shutil
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import agent_archive as aa
import privacy_filter
from agentarchive import exclusion, storage
from privacy_filter import transcript_is_excluded, workspace_is_excluded
from transcript_viewer import Registry


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


class WorkspaceExclusionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.temp.name)
        self.private = self.root / "private"
        self.config = aa.default_config(self.root / "state")
        self.config["excluded_workspaces"] = [str(self.private)]
        self.config["legacy_indexes"] = []
        for harness, definition in self.config["sources"].items():
            definition["root"] = str(self.root / harness)
        self.claude = self.root / "claude"
        self.codex = self.root / "codex"
        self.config["sources"]["claude"].update(
            root=str(self.claude), paths=["projects"], sqlite=[]
        )
        self.config["sources"]["codex"].update(
            root=str(self.codex), paths=["sessions"], sqlite=[]
        )
        aa.ensure_private_tree(self.root / "state")
        aa.connect_catalog(self.config).close()

    def tearDown(self):
        self.temp.cleanup()

    def fixtures(self):
        ids = {
            "private_claude": "11111111-1111-4111-8111-111111111111",
            "public_claude": "22222222-2222-4222-8222-222222222222",
            "private_codex": "33333333-3333-4333-8333-333333333333",
            "public_codex": "44444444-4444-4444-8444-444444444444",
        }
        paths = {
            "private_claude": self.claude / "projects/private" / f"{ids['private_claude']}.jsonl",
            "public_claude": self.claude / "projects/public" / f"{ids['public_claude']}.jsonl",
            "private_codex": self.codex / "sessions/2026/08/17" / f"rollout-{ids['private_codex']}.jsonl",
            "public_codex": self.codex / "sessions/2026/08/17" / f"rollout-{ids['public_codex']}.jsonl",
        }
        for name in ("private_claude", "public_claude"):
            cwd = self.private / "nested" if name.startswith("private") else self.root / "public"
            write_jsonl(paths[name], [{"type": "user", "sessionId": ids[name], "cwd": str(cwd),
                                      "message": {"content": name}}])
        for name in ("private_codex", "public_codex"):
            cwd = self.private / "nested" if name.startswith("private") else self.root / "public"
            write_jsonl(paths[name], [{"type": "session_meta", "payload": {
                "id": ids[name], "session_id": ids[name], "cwd": str(cwd)}}])
        return ids, paths

    def test_capture_search_and_viewer_enforce_both_harnesses(self):
        ids, paths = self.fixtures()
        self.assertTrue(workspace_is_excluded(self.config, str(self.private / "child")))
        self.assertTrue(transcript_is_excluded(self.config, paths["private_claude"]))
        self.assertTrue(transcript_is_excluded(self.config, paths["private_codex"]))
        stage = self.root / "stage"
        warnings = aa.stage_sources(self.config, stage)
        staged = {path.name for path in (stage / "data").rglob("*.jsonl")}
        self.assertNotIn(paths["private_claude"].name, staged)
        self.assertNotIn(paths["private_codex"].name, staged)
        self.assertIn(paths["public_claude"].name, staged)
        self.assertIn(paths["public_codex"].name, staged)
        self.assertTrue(any("claude=1" in item and "codex=1" in item for item in warnings))
        conn = aa.connect_catalog(self.config)
        try:
            aa.index_capture(self.config, conn, stage, "viewer-inventory", [])
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(aa.search_archive(self.config, ids["private_codex"]), [])
        owners = {source.owner for source in Registry(self.config).sources.values()}
        self.assertNotIn(ids["private_claude"], owners)
        self.assertNotIn(ids["private_codex"], owners)
        self.assertIn(ids["public_claude"], owners)
        self.assertIn(ids["public_codex"], owners)

    def test_claude_hook_refuses_private_checkpoint_and_queue(self):
        ids, paths = self.fixtures()
        payload = {"session_id": ids["private_claude"],
                   "transcript_path": str(paths["private_claude"]),
                   "cwd": str(self.private / "nested"), "reason": "SessionEnd"}
        stdin = SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode()))
        with mock.patch.object(aa.sys, "stdin", stdin):
            result = aa.enqueue_hook(self.config)
        self.assertEqual(result["status"], "excluded_workspace")
        self.assertFalse(any((self.root / "state" / "queue").iterdir()))
        self.assertFalse((self.root / "state" / "inbox").exists())

    def test_workspace_alias_uses_filesystem_case_sensitivity(self):
        self.private.mkdir()
        alias = self.private.with_name(self.private.name.upper())
        self.assertEqual(workspace_is_excluded(self.config, str(alias / "child")), alias.exists())

    def test_parent_exclusion_covers_children_originals_and_hook_copies(self):
        ids, paths = self.fixtures()
        parent = paths["private_claude"]
        children = parent.with_suffix("")
        row = {"type": "user", "sessionId": ids["private_claude"], "message": {"content": "privatefixture"}}
        for path in (children / "subagents/agent-a.jsonl", parent.with_suffix(".jsonl.pre-import"),
                     self.root / "state/inbox/claude" / parent.stem / "checkpoint" / parent.name):
            write_jsonl(path, [row])
        output = children / "tool-results/result.txt"
        output.parent.mkdir()
        output.write_text("privatefixture")
        stage = self.root / "stage"
        aa.stage_sources(self.config, stage)
        self.assertFalse(any(path.is_file() and (parent.stem in str(path) or path.name == "result.txt")
                             for path in (stage / "data").rglob("*")))
        self.assertTrue((stage / "data/claude" / paths["public_claude"].relative_to(self.claude)).is_file())

    def test_repeated_public_metadata_does_not_hide_a_later_excluded_workspace(self):
        path = self.root / "mixed.jsonl"
        rows = [{"cwd": str(self.root / "public")}] * 100
        rows.append({"payload": {"workspace_roots": [str(self.private / "nested")]}})
        write_jsonl(path, rows)
        with mock.patch.object(privacy_filter, "workspace_is_excluded", wraps=workspace_is_excluded) as checked:
            self.assertTrue(transcript_is_excluded(self.config, path))
        self.assertEqual(checked.call_count, 2)

    def test_tool_call_refresh_does_not_reintroduce_excluded_transcripts(self):
        _, paths = self.fixtures()
        for name in ("private_codex", "public_codex"):
            with paths[name].open("a") as handle:
                handle.write(json.dumps({"type": "response_item", "payload": {
                    "type": "custom_tool_call", "name": "exec", "input": name + "commandneedle",
                }}) + "\n")
        stage = self.root / "stage"
        aa.stage_sources(self.config, stage)
        conn = aa.connect_catalog(self.config)
        try:
            aa.index_capture(self.config, conn, stage, "refresh", [])
            conn.execute("UPDATE indexed_files SET tool_calls_version=0")
            conn.commit()
            aa.index_capture(self.config, conn, stage, "backfill", [])
        finally:
            conn.close()
        self.assertEqual(aa.search_archive(self.config, "private_codexcommandneedle"), [])
        self.assertEqual(len(aa.search_archive(self.config, "public_codexcommandneedle")), 1)

    def test_large_header_and_late_workspace_are_filtered_at_capture_and_open(self):
        ids, paths = self.fixtures()
        private = paths["private_codex"]
        public = paths["public_codex"]
        padding = "x" * (512 * 1024 + 100)
        write_jsonl(private, [{"type": "session_meta", "payload": {
            "instructions": padding, "cwd": str(self.private), "id": ids["private_codex"]}}])
        with public.open("a") as f:
            f.write(json.dumps({"type": "response_item", "payload": {"type": "message",
                "role": "user", "content": [{"type": "input_text", "text": "publicfixtureprompt"}]}}) + "\n")
            f.write(json.dumps({"message": {"text": padding, "cwd": str(self.private)}}) + "\n")
            f.write(json.dumps({"type": "event_msg", "payload": {
                "type": "agent_reasoning", "text": "reasoningfixture"}}) + "\n")
        first = self.root / "first"
        aa.stage_sources(self.config, first)
        self.assertFalse((first / "data/codex" / private.relative_to(self.codex)).exists())
        with aa.connect_catalog(self.config) as conn:
            aa.index_capture(self.config, conn, first, "public", [])
            aa.reasoning_index.index_stage(conn, first, "public")
            payload_id = conn.execute("SELECT payload_id FROM reasoning_payloads").fetchone()[0]
        self.assertTrue(aa.search_archive(self.config, "publicfixtureprompt"))
        registry = Registry(self.config)
        source_id = registry.by_path[str(public.resolve())]
        with public.open("a") as f:
            f.write(json.dumps({"type": "turn_context", "payload": {"cwd": str(self.private)}}) + "\n")
        with self.assertRaises(KeyError):
            registry.source(source_id)
        self.assertFalse(aa.search_archive(self.config, "publicfixtureprompt"))
        with self.assertRaisesRegex(ValueError, "excluded workspace"):
            aa.indexed_context(self.config, f"r:codex:{payload_id}")
        excluded = set()
        second = self.root / "second"
        aa.stage_sources(self.config, second, excluded)
        self.assertFalse((second / "data/codex" / public.relative_to(self.codex)).exists())
        with aa.connect_catalog(self.config) as conn:
            self.assertEqual(aa.purge_excluded_sessions(self.config, conn, excluded), 1)
            self.assertIsNone(conn.execute("SELECT 1 FROM sessions WHERE session_id=?",
                                           (ids["public_codex"],)).fetchone())

    def test_new_exclusion_purges_prior_derived_content(self):
        conn = aa.connect_catalog(self.config)
        capsule = self.root / "state/indexes/sessions/codex/private.md"
        capsule.parent.mkdir(parents=True, exist_ok=True)
        capsule.write_text("private", encoding="utf-8")
        key = ("codex", "private-session")
        conn.execute(
            "INSERT INTO sessions(harness,session_id,cwd,source_relpath,updated_capture,capsule_path) "
            "VALUES(?,?,?,?,?,?)", (*key, str(self.private), "sessions/private.jsonl", "capture", str(capsule))
        )
        cursor = conn.execute(
            "INSERT INTO blocks(harness,session_id,source_relpath,line_no,block_index,text,text_sha256,capture_id) "
            "VALUES(?,?,?,?,?,?,?,?)", (*key, "sessions/private.jsonl", 1, 0, "private", "hash", "capture")
        )
        conn.execute("INSERT INTO blocks_fts VALUES(?,?,?,?,?,?,?,?,?)",
                     ("private", *key, "sessions/private.jsonl", 1, cursor.lastrowid, "user", "text", ""))
        payload = conn.execute(
            "INSERT INTO reasoning_payloads(text_sha256,text) VALUES('reason-hash','private reason')"
        ).lastrowid
        conn.execute(
            "INSERT INTO reasoning_occurrences(payload_id,harness,session_id,source_relpath,line_no,kind,capture_id) "
            "VALUES(?,?,?,?,?,?,?)", (payload, *key, "sessions/private.jsonl", 2, "agent_reasoning", "capture")
        )
        conn.commit()
        self.assertEqual(aa.purge_excluded_sessions(self.config, conn), 1)
        for table in ("sessions", "blocks", "blocks_fts", "reasoning_payloads", "reasoning_fts"):
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
        conn.close()
        self.assertFalse(capsule.exists())

    def test_incremental_workspace_cache_skips_unchanged_never_stores_excluded_and_catches_changes(self):
        ids, paths = self.fixtures()
        parent = paths["private_claude"]
        child = parent.with_suffix("") / "subagents/agent-child.jsonl"
        write_jsonl(child, [{"type": "user", "sessionId": ids["private_claude"], "message": {"content": "child"}}])
        conn = aa.connect_catalog(self.config)
        try:
            # First pass populates transcript_workspaces for public files only.
            first_stage = self.root / "stage1"
            aa.stage_sources(self.config, first_stage, conn=conn)
            cached_rows = conn.execute("SELECT harness, relpath, workspaces_json FROM transcript_workspaces").fetchall()
            cached_keys = {(r["harness"], r["relpath"]) for r in cached_rows}
            pub_claude_rel = paths["public_claude"].relative_to(self.claude).as_posix()
            pub_codex_rel = paths["public_codex"].relative_to(self.codex).as_posix()
            priv_claude_rel = paths["private_claude"].relative_to(self.claude).as_posix()
            child_rel = child.relative_to(self.claude).as_posix()
            self.assertIn(("claude", pub_claude_rel), cached_keys)
            self.assertIn(("codex", pub_codex_rel), cached_keys)
            # Zero private or private-child rows ever written to catalog.sqlite.
            self.assertNotIn(("claude", priv_claude_rel), cached_keys)
            self.assertNotIn(("claude", child_rel), cached_keys)
            for row in cached_rows:
                self.assertNotIn(str(self.private), row["workspaces_json"])

            # Second pass skips scanning unchanged public files completely.
            second_stage = self.root / "stage2"
            scanned_paths = []
            orig_scan = privacy_filter.scan_transcript_workspaces
            def spy_scan(path, **kwargs):
                scanned_paths.append(path.name)
                return orig_scan(path, **kwargs)
            with mock.patch("agentarchive.exclusion.scan_transcript_workspaces", side_effect=spy_scan):
                aa.stage_sources(self.config, second_stage, conn=conn)
            self.assertNotIn(paths["public_claude"].name, scanned_paths)
            self.assertNotIn(paths["public_codex"].name, scanned_paths)

            # Appending an excluded workspace to a previously cached public file catches and removes it.
            with paths["public_codex"].open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"type": "turn_context", "payload": {"cwd": str(self.private)}}) + "\n")
            third_stage = self.root / "stage3"
            aa.stage_sources(self.config, third_stage, conn=conn)
            self.assertFalse((third_stage / "data/codex" / pub_codex_rel).exists())
            self.assertIsNone(
                conn.execute("SELECT 1 FROM transcript_workspaces WHERE harness='codex' AND relpath=?", (pub_codex_rel,)).fetchone()
            )

            # Adding a new excluded workspace catches an unchanged cached public file without re-reading disk.
            self.config["excluded_workspaces"].append(str(self.root / "public"))
            fourth_stage = self.root / "stage4"
            aa.stage_sources(self.config, fourth_stage, conn=conn)
            self.assertFalse((fourth_stage / "data/claude" / pub_claude_rel).exists())
            self.assertIsNone(
                conn.execute("SELECT 1 FROM transcript_workspaces WHERE harness='claude' AND relpath=?", (pub_claude_rel,)).fetchone()
            )
        finally:
            conn.close()

    def test_escaped_unicode_workspace_key_is_excluded_and_prose_unicode_is_safe(self):
        escaped = self.root / "escaped.jsonl"
        escaped.write_text('{"\\u0063wd": ' + json.dumps(str(self.private / "sub")) + '}\n', encoding="utf-8")
        self.assertTrue(transcript_is_excluded(self.config, escaped))
        prose = self.root / "prose.jsonl"
        prose.write_text('{"type": "assistant", "text": "hello \\u2014 ' + str(self.private) + '"}\n', encoding="utf-8")
        self.assertFalse(transcript_is_excluded(self.config, prose))

    def test_search_and_context_use_workspace_cache_and_still_catch_appended_exclusion(self):
        _, paths = self.fixtures()
        public = paths["public_codex"]
        with public.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "cachedsearchneedle"}],
                },
            }) + "\n")
        conn = aa.connect_catalog(self.config)
        try:
            stage = self.root / "stage_cached_search"
            aa.stage_sources(self.config, stage, conn=conn)
            aa.index_capture(self.config, conn, stage, "c-cached", [])
            conn.commit()
        finally:
            conn.close()
        with mock.patch.object(
            privacy_filter, "scan_transcript_workspaces", wraps=privacy_filter.scan_transcript_workspaces
        ) as spy_scan:
            hits = aa.search_archive(self.config, "cachedsearchneedle")
            self.assertEqual(len(hits), 1)
            ctx = aa.indexed_context(self.config, hits[0]["hit_id"])
            self.assertIn("cachedsearchneedle", ctx)
        self.assertEqual(spy_scan.call_count, 0)
        # Appending an excluded workspace after capture must immediately reject both search and context.
        with public.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "turn_context", "payload": {"cwd": str(self.private)}}) + "\n")
        self.assertEqual(aa.search_archive(self.config, "cachedsearchneedle"), [])
        with self.assertRaisesRegex(ValueError, "excluded workspace"):
            aa.indexed_context(self.config, hits[0]["hit_id"])


class PrivateClaudeFolderTests(unittest.TestCase):
    """Notes and state in a project folder name no workspace; the folder name is the only evidence."""

    def staged_folders(self, private, folders):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            projects = root / "claude/projects"
            for index, (name, workspace) in enumerate(folders.items()):
                (projects / name / "memory").mkdir(parents=True)
                (projects / name / "memory/note.md").write_text("a note", encoding="utf-8")
                (projects / name / "state.json").write_text("{}", encoding="utf-8")
                if workspace:
                    write_jsonl(projects / name / f"11111111-1111-4111-8111-11111111111{index}.jsonl", [{"cwd": workspace}])
            config = aa.default_config(root / "state")
            config["excluded_workspaces"] = [private]
            config["sources"] = {"claude": {"root": str(root / "claude"), "paths": ["projects"], "sqlite": []}}
            aa.ensure_private_tree(root / "state")
            conn = aa.connect_catalog(config)
            try:
                stage = root / "stage"
                warnings = aa.stage_sources(config, stage, set(), conn=conn)
            finally:
                conn.close()
            self.assertEqual(sorted(path.name for path in projects.iterdir()), sorted(folders), "live files are untouched")
            return sorted(path.name for path in (stage / "data/claude/projects").iterdir()), warnings

    def test_notes_of_an_excluded_workspace_and_its_children_are_dropped(self):
        kept, warnings = self.staged_folders("/work/private", {
            "-work-private": None, "-work-private-child": None, "-work-private--claude-worktrees-x": None,
            "-work-privateer": None, "-work-public": "/work/public",
        })
        self.assertEqual(kept, ["-work-privateer", "-work-public"])
        self.assertIn("claude project folders=3", " ".join(warnings))

    def test_ambiguous_folder_stays_only_with_a_public_transcript_of_that_name(self):
        kept, _ = self.staged_folders("/work/private", {
            "-work-private-a": "/work/private-a",   # a public sibling that shares the encoded prefix
            "-work-private-b": "/work/elsewhere",   # visited a public folder, proves nothing about its own
            "-work-private": "/work/private",
        })
        self.assertEqual(kept, ["-work-private-a"])

    def test_folders_named_after_a_workspace_go_with_its_last_session(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            pi, kimi = root / "pi/sessions", root / "kimi/sessions"
            session = "11111111-1111-4111-8111-111111111111"
            write_jsonl(pi / f"--work-private-plan--/{session}.jsonl", [{"type": "session", "id": session, "cwd": "/work/private/plan"}])
            other = "22222222-2222-4222-8222-222222222222"
            write_jsonl(pi / f"--work-public--/{other}.jsonl", [{"type": "session", "id": other, "cwd": "/work/public"}])
            for name, session, workspace in (
                    ("wd_plan_0a1b2c", session, "/work/private/plan"), ("wd_public_3d4e5f", other, "/work/public")):
                write_jsonl(kimi / name / f"session_{session}/agents/main/wire.jsonl", [{"type": "metadata"}])
                (kimi / name / f"session_{session}/state.json").write_text(json.dumps({"cwd": workspace}), encoding="utf-8")
            config = aa.default_config(root / "state")
            config["excluded_workspaces"] = ["/work/private"]
            config["sources"] = {
                harness: {"root": str(root / harness), "paths": ["sessions"], "sqlite": []} for harness in ("pi", "kimi")}
            aa.ensure_private_tree(root / "state")
            with contextlib.closing(aa.connect_catalog(config)) as conn:
                aa.stage_sources(config, root / "stage", set(), conn=conn)
            kept = sorted(path.name for path in (root / "stage/data").glob("*/sessions/*"))
            self.assertEqual(kept, ["--work-public--", "wd_public_3d4e5f"])



class SharedFileTests(unittest.TestCase):
    """What sessions leave outside their transcripts: every private piece says SECRET, every public one says shared."""

    PRIVATE, CHILD, PUBLIC, UNKNOWN, PROJECT, ATTACHED, LOST = (
        f"{digit * 8}-{digit * 4}-4{digit * 3}-8{digit * 3}-{digit * 12}" for digit in "1234567")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name).resolve()
        self.home, self.public, self.private = self.root / "home", str(self.root / "work"), str(self.root / "incognito/plan")
        self.config = aa.default_config(self.root / "state")
        self.config["excluded_workspaces"] = [str(self.root / "incognito")]
        self.config["sources"] = {
            "claude": {"root": str(self.home / "claude"), "sqlite": [], "paths": [
                "projects", "file-history", "tasks", "jobs", "plans", "paste-cache", "history.jsonl", "settings.json"]},
            "codex": {"root": str(self.home / "codex"), "sqlite": ["state_5.sqlite", "thread_history_1.sqlite"], "paths": [
                "sessions", "attachments", "automations", "memories", "history.jsonl", "session_index.jsonl",
                ".codex-global-state.json", "config.toml"]},
            "muse": {"root": str(self.home / "muse"), "sqlite": [], "paths": ["tui-history.jsonl"]},
        }
        aa.ensure_private_tree(self.root / "state")
        self.conn = aa.connect_catalog(self.config)
        self.addCleanup(self.conn.close)
        self.claude_files()
        self.codex_files()

    def write(self, relative, content):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return path

    def claude_files(self):
        sessions = ((self.PRIVATE, self.private, "SECRET", "sly-secret-fox"), (self.PUBLIC, self.public, "shared", "calm-open-sea"))
        for session, workspace, word, slug in sessions:
            self.write(f"claude/projects/{word}/{session}.jsonl", json.dumps(
                {"type": "user", "sessionId": session, "cwd": workspace, "slug": slug, "message": {"content": word}}, separators=(",", ":")) + "\n")
            self.write(f"claude/file-history/{session}/0a1b@v1", f"{word} code")
            self.write(f"claude/tasks/{session}/1.json", {"subject": word})
            self.write(f"claude/jobs/{word}/state.json", {"sessionId": session, "cwd": workspace, "intent": word})
            self.write(f"claude/paste-cache/{word}.txt", f"{word} paste")
            self.write(f"claude/plans/{slug}.md", f"{word} plan")
        self.write(f"claude/file-history/{self.UNKNOWN}/0a1b@v2", "a file that the public session edited too")
        self.write(f"claude/file-history/{self.LOST}/0c1d@v1", "SECRET, for all we know")
        write_jsonl(self.home / "claude/history.jsonl", [
            {"display": word, "project": workspace, "sessionId": session, "pastedContents": {"1": {"contentHash": word}}}
            for session, workspace, word, _ in sessions
        ])
        self.write("claude/settings.json", {"permissions": {"deny": [f"Read(/{self.private}/**)"]}, "note": "shared"})
        (self.home / "muse").mkdir()
        (self.home / "muse/tui-history.jsonl").write_text("".join(json.dumps(line) + "\n" for line in (
            "SECRET prompt", {"project": self.private, "session": self.PRIVATE}, "shared prompt", {"project": self.public})), encoding="utf-8")

    def codex_files(self):
        threads = ((self.PRIVATE, self.private, "SECRET"), (self.CHILD, self.public, "SECRET child"), (self.PUBLIC, self.public, "shared"))
        for thread, workspace, word in threads:
            write_jsonl(self.home / f"codex/sessions/2026/12/01/rollout-2026-12-01T00-00-00-{thread}.jsonl", [
                {"type": "session_meta", "payload": {"id": thread, "cwd": workspace, "note": word}}])
            self.write(f"codex/memories/rollout_summaries/{word}.md", f"thread_id: {thread}\ncwd: {workspace}\n\n{word}\n")
        write_jsonl(self.home / "codex/session_index.jsonl", [{"id": thread, "thread_name": word} for thread, _, word in threads])
        write_jsonl(self.home / "codex/history.jsonl", [{"session_id": thread, "text": word} for thread, _, word in threads])
        self.write("codex/memories/raw_memories.md", "# Raw Memories\n\n" + "".join(
            f"## Thread `{thread}`\ncwd: {workspace}\n\n{word}\n\n" for thread, workspace, word in threads))
        self.write(f"codex/attachments/{self.ATTACHED}/pasted.txt", "SECRET paste")
        self.write("codex/automations/hourly/automation.toml", f'name = "SECRET"\ncwds = [\n  "{self.private}",\n]\n')
        self.write("codex/automations/daily/automation.toml", f'name = "shared"\ncwds = ["{self.public}"]\n')
        self.write("codex/config.toml", f'model = "shared"\n\n[projects."{self.private}"]\nnote = "SECRET"\n\n[projects."{self.public}"]\nnote = "shared"\n')
        self.state = {
            "order": [self.PROJECT, "shared"], "roots": [self.private, self.public], f"tabs:{self.PRIVATE}": {"title": "SECRET"},
            "projects": {self.PROJECT: {"name": "SECRET", "rootPaths": [self.private]},
                         self.UNKNOWN: {"name": "shared", "rootPaths": [self.public], "threadIds": [self.PRIVATE]}},
            "prompts": {self.PRIVATE: ["SECRET"], "new": ["shared"]}, "open": self.CHILD,
        }
        self.write("codex/.codex-global-state.json", json.dumps(self.state, separators=(",", ":")))
        with contextlib.closing(sqlite3.connect(self.home / "codex/state_5.sqlite")) as conn:
            conn.executescript(
                "CREATE TABLE threads(id TEXT PRIMARY KEY, cwd TEXT, title TEXT);"
                "CREATE TABLE thread_spawn_edges(parent_thread_id TEXT, child_thread_id TEXT PRIMARY KEY);"
                "CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT); CREATE TABLE project_roots(project_id TEXT, path TEXT);"
                "CREATE TABLE migration(last_checked_thread_id TEXT, note TEXT);")
            conn.executemany("INSERT INTO threads VALUES(?,?,?)", threads)
            conn.execute("INSERT INTO threads VALUES('gone','/elsewhere',?)", ("SECRET left in unused space " * 40,))
            conn.execute("INSERT INTO thread_spawn_edges VALUES(?,?)", (self.PRIVATE, self.CHILD))
            conn.executemany("INSERT INTO projects VALUES(?,?)", [(self.PROJECT, "SECRET"), (self.UNKNOWN, "shared")])
            conn.executemany("INSERT INTO project_roots VALUES(?,?)", [(self.PROJECT, self.private), (self.UNKNOWN, self.public)])
            conn.execute("INSERT INTO migration VALUES('none','shared')")
            conn.execute("DELETE FROM threads WHERE id='gone'")
            conn.commit()
        with contextlib.closing(sqlite3.connect(self.home / "codex/thread_history_1.sqlite")) as conn:
            # Scraps that the app's own SQLite leaves inside half-used pages are beyond what deleting rows can clear.
            conn.executescript("PRAGMA secure_delete=ON; PRAGMA auto_vacuum=2; CREATE TABLE thread_items(thread_id TEXT, item_json TEXT);")
            conn.executemany("INSERT INTO thread_items VALUES(?,?)", [
                (thread, f"{word} " * 900 + (f"/attachments/{self.ATTACHED}/pasted.txt" if thread == self.PRIVATE else ""))
                for thread, _, word in threads for _ in range(9)])
            conn.commit()

    def stage(self, excluded=None):
        warnings = aa.stage_sources(self.config, self.root / "stage", excluded, conn=self.conn)
        data = self.root / "stage/data"
        return data, {path.relative_to(data).as_posix(): path for path in sorted(data.rglob("*")) if path.is_file()}, warnings

    def assert_public(self, files, *extra):
        private = [value.encode() for value in ("SECRET", self.PRIVATE, self.CHILD, self.PROJECT, self.ATTACHED, "incognito", *extra)]
        for relative, path in files.items():
            if relative.startswith("agentarchive/") or relative == "claude/settings.json":
                continue  # They name the folder because they keep others out of it.
            for value in private:
                self.assertFalse(value in relative.encode() + b"\0" + path.read_bytes(), f"{relative} holds {value!r}")

    def test_nothing_private_is_left_and_everything_public_stays(self):
        before = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}
        for limit in (exclusion.REWRITE_BELOW, 0):  # Rewriting a database, and deleting inside a large one.
            with self.subTest(rewrite_below=limit), mock.patch.object(exclusion, "REWRITE_BELOW", limit):
                excluded = set()
                data, files, warnings = self.stage(excluded)
                if not limit:  # The unused space of a large one goes with its free pages only.
                    files.pop("codex/sqlite_consistent/state_5.sqlite")
                self.assert_public(files)
                self.assertIn("database rows=", " ".join(warnings))
                self.assertIn(("claude", f"file-history/{self.PRIVATE}/0a1b@v1"), excluded)
                kept = [name for name in files if "sqlite" not in name and not name.startswith("agentarchive/")]
                self.assertEqual(kept, sorted([
                    *(f"claude/{name}" for name in (
                        f"projects/shared/{self.PUBLIC}.jsonl", f"file-history/{self.PUBLIC}/0a1b@v1", f"file-history/{self.UNKNOWN}/0a1b@v2",
                        f"tasks/{self.PUBLIC}/1.json", "jobs/shared/state.json", "paste-cache/shared.txt", "plans/calm-open-sea.md", "history.jsonl", "settings.json")),
                    *(f"codex/{name}" for name in (
                        f"sessions/2026/12/01/rollout-2026-12-01T00-00-00-{self.PUBLIC}.jsonl", "memories/raw_memories.md",
                        "memories/rollout_summaries/shared.md", "automations/daily/automation.toml", "history.jsonl",
                        "session_index.jsonl", ".codex-global-state.json", "config.toml")),
                    "muse/tui-history.jsonl",
                ]))
                for name in ("claude/history.jsonl", "codex/history.jsonl", "codex/session_index.jsonl"):
                    self.assertEqual((data / name).read_bytes(), (self.home / name).read_bytes().splitlines(True)[-1], name)
                self.assertEqual((data / "claude/settings.json").read_bytes(), (self.home / "claude/settings.json").read_bytes())
                self.assertEqual((data / "muse/tui-history.jsonl").read_text().splitlines()[0], '"shared prompt"')
                self.assertEqual((data / "codex/config.toml").read_text(),
                                 f'model = "shared"\n\n[projects."{self.public}"]\nnote = "shared"\n')
                self.assertEqual(json.loads((data / "codex/.codex-global-state.json").read_text()), {
                    "order": ["shared"], "roots": [self.public], "prompts": {"new": ["shared"]},
                    "projects": {self.UNKNOWN: {"name": "shared", "rootPaths": [self.public], "threadIds": []}},
                })
                with contextlib.closing(sqlite3.connect(data / "codex/sqlite_consistent/state_5.sqlite")) as conn:
                    rows = {table: conn.execute(f"SELECT * FROM {table}").fetchall() for table in (
                        "threads", "thread_spawn_edges", "projects", "project_roots", "migration")}
                self.assertEqual(rows, {
                    "threads": [(self.PUBLIC, self.public, "shared")], "thread_spawn_edges": [], "migration": [("none", "shared")],
                    "projects": [(self.UNKNOWN, "shared")], "project_roots": [(self.UNKNOWN, self.public)],
                })
                with contextlib.closing(sqlite3.connect(data / "codex/sqlite_consistent/thread_history_1.sqlite")) as conn:
                    self.assertEqual(conn.execute("SELECT thread_id,count(*) FROM thread_items").fetchall(), [(self.PUBLIC, 9)])
                    self.assertEqual(conn.execute("PRAGMA freelist_count").fetchone(), (0,))
        self.assertEqual({path: path.read_bytes() for path in before}, before, "live files are never touched")

    def test_an_unchanged_source_gives_the_same_files_and_a_new_exclusion_other_ones(self):
        _, files, _ = self.stage()
        first = {name: (path.stat().st_size, path.stat().st_mtime_ns, path.read_bytes()) for name, path in files.items()}
        _, files, _ = self.stage()
        self.assertEqual({name: (path.stat().st_size, path.stat().st_mtime_ns, path.read_bytes()) for name, path in files.items()}, first)
        self.config["excluded_workspaces"].append(self.public)
        _, files, _ = self.stage()
        self.assert_public(files, "shared prompt", self.PUBLIC)
        database = files["codex/sqlite_consistent/state_5.sqlite"].stat()
        self.assertNotEqual((database.st_size, database.st_mtime_ns), first["codex/sqlite_consistent/state_5.sqlite"][:2])

    def test_a_file_that_cannot_be_checked_stays_out_unless_it_names_nothing_private(self):
        self.write("codex/.codex-global-state.json", '{"open": "' + self.PRIVATE)
        self.write("claude/settings.json", '{"note": "shared"')
        self.write("codex/state_5.sqlite", "not a database SECRET")
        _, files, warnings = self.stage()
        self.assertNotIn("codex/.codex-global-state.json", files)
        self.assertNotIn("codex/sqlite_consistent/state_5.sqlite", files)
        self.assertEqual(files["claude/settings.json"].read_text(), '{"note": "shared"')
        self.assertIn("left out .codex-global-state.json", " ".join(warnings))

    def test_a_capture_interrupted_before_the_filter_is_filtered_when_audited(self):
        stage = self.root / "state/staging/interrupted"
        for harness in ("claude", "codex", "muse"):
            shutil.copytree(self.home / harness, stage / "data" / harness)
        (stage / "data/codex/sqlite_consistent").mkdir()
        for database in (stage / "data/codex").glob("*.sqlite"):
            database.rename(database.parent / "sqlite_consistent" / database.name)
        with mock.patch.object(storage, "known_restic_snapshot_ids", return_value=set()):
            audited = aa.audit_staging(self.config, self.conn)
            self.assertEqual(aa.audit_staging(self.config, self.conn)["totals"], audited["totals"])
        self.assert_public({path.relative_to(stage / "data").as_posix(): path for path in (stage / "data").rglob("*") if path.is_file()})
        self.assertTrue(audited["_full_audits"][0]["files"])
        self.assertNotIn(self.PRIVATE, json.dumps(audited["_full_audits"]))

    def test_a_session_that_turns_private_leaves_the_file_history_too(self):
        def capture(name):
            entries, excluded = [], set()
            aa.stage_sources(self.config, self.root / "stage", excluded, conn=self.conn, stage_entries=entries)
            aa.purge_excluded_sessions(self.config, self.conn, excluded)
            rows, _ = aa.inventory_stage(self.conn, self.root / "stage", name, stage_entries=entries)
            self.conn.execute("INSERT INTO captures(capture_id,started_utc,reason,status) VALUES(?,'now','test','capturing')", (name,))
            aa.persist_inventory(self.conn, name, rows)
            named = [row["relpath"] for row in rows if self.PUBLIC in row["relpath"]]
            return named + [row[0] for table in ("files", "latest_files", "transcript_workspaces") for row in self.conn.execute(
                f"SELECT relpath FROM {table} WHERE instr(relpath,?)", (self.PUBLIC,))]
        self.assertTrue(capture("one"))
        transcript = self.home / f"claude/projects/shared/{self.PUBLIC}.jsonl"
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "user", "sessionId": self.PUBLIC, "cwd": self.private}) + "\n")
        self.assertEqual([name for name in capture("two") if not name.startswith("sessions/")], [])


if __name__ == "__main__":
    unittest.main()
