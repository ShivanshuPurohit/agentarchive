"""The installed CLI must work without the source checkout on sys.path."""

import contextlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import agent_archive as aa
from agentarchive import install, runtime, storage


class ArchiveRuntimeTests(unittest.TestCase):
    def run_cli(self, entrypoint, config, cwd):
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        result = subprocess.run(
            [sys.executable, str(entrypoint), "--config", str(config),
             "search", "absent-test-evidence", "--json"],
            cwd=cwd, env=env, capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(result.stdout), [])

    def config(self, root):
        config = aa.default_config(root / "state")
        config["legacy_indexes"] = []
        for harness, definition in config["sources"].items():
            definition["root"] = str(root / "live" / harness)
            pathlib.Path(definition["root"]).mkdir(parents=True)
        aa.write_json(root / "live/claude/settings.json", {})
        aa.ensure_private_tree(root / "state")
        aa.connect_catalog(config).close()
        path = root / "state/config.json"
        aa.write_json(path, config)
        return path

    def test_install_and_repackage_keep_the_complete_runtime(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            config = self.config(root)
            previous = aa.load_config(config)
            previous["sources"].pop("pi")
            previous["sources"].pop("antigravity")
            aa.write_json(config, previous)
            dropped = [root / "state/bin/export-portable-state", root / "state/bin/agentarchive/portable.py"]
            for path in dropped:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            with (
                mock.patch.object(install.configuration, "HOME", root / "home"),
                mock.patch.object(install, "HOME", root / "home"),
                mock.patch.object(storage, "ensure_keychain_password"),
                mock.patch.object(storage, "ensure_repository"),
            ):
                result = install.install(config)
            self.assertFalse([path for path in dropped if path.exists()], "an upgrade removes commands that are gone")
            self.assertEqual(aa.load_config(config)["sources"]["pi"]["paths"], ["sessions"])
            self.assertIn("antigravity/brain", aa.load_config(config)["sources"]["antigravity"]["paths"])
            self.assertIn("antigravity-cli/brain", aa.load_config(config)["sources"]["antigravity"]["paths"])
            self.run_cli(pathlib.Path(result["installed"]), config, root)
            runtime.copy_runtime(root / "state/bin", root / "repackaged")
            self.run_cli(root / "repackaged/agent-archive", config, root)
            # Restored code includes the same package needed by the installed CLI.
            stage = root / "stage"
            cfg = aa.load_config(config)
            for definition in cfg["sources"].values():
                definition.update(paths=[], sqlite=[])
            aa.stage_sources(cfg, stage)
            self.assertTrue((stage / "data/agentarchive/agentarchive/indexing.py").is_file())
            env = os.environ.copy()
            env.pop("PYTHONPATH", None)
            subprocess.run(
                [sys.executable, "-c", "import transcript_viewer"],
                cwd=stage / "data/agentarchive", env=env,
                capture_output=True, text=True, check=True,
            )

    def test_query_words_join_without_shell_quotes(self):
        with tempfile.TemporaryDirectory() as temp:
            config = self.config(pathlib.Path(temp))
            with mock.patch.object(aa, "search_archive", return_value=[]) as search:
                self.assertEqual(aa.main(["--config", str(config), "search", "timeout", "AND", "retry", "--json"]), 0)
            search.assert_called_once_with(mock.ANY, "timeout AND retry", 8, reasoning_only=False)

    def test_argument_errors_show_only_the_subcommand_usage(self):
        with tempfile.TemporaryDirectory() as temp:
            config = self.config(pathlib.Path(temp))
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as exit_info:
                aa.main(["--config", str(config), "context", "i:claude:1", "--bogus"])
            self.assertEqual(exit_info.exception.code, 2)
            self.assertIn("usage: agent-archive context", stderr.getvalue())
            self.assertNotIn("install", stderr.getvalue())

    def test_context_errors_list_the_coordinate_forms(self):
        with tempfile.TemporaryDirectory() as temp:
            config = self.config(pathlib.Path(temp))
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertEqual(aa.main(["--config", str(config), "context", "nonsense"]), 2)
            self.assertIn("unrecognized context target 'nonsense'", stderr.getvalue())
            self.assertIn("i:{claude,codex,pi,muse,kimi,antigravity}:BLOCK_ID", stderr.getvalue())
