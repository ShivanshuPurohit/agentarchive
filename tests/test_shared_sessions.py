"""Devices exchange sessions through one real restic repository; nothing private or local goes along."""
import base64
import contextlib
import hashlib
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import agent_archive as aa
from agentarchive import capture, common, config as configuration, offsite, schedule, storage
from transcript_viewer import Registry


# Empty repositories, password = name. Restic spends half a second deriving an ordinary key every
# time it starts; the keys of these two were re-encrypted with the cheapest scrypt parameters.
REPOSITORIES = {
    "local": (
        '5bTWSK5USygBDsLHnZJ9IQUE1YXNBXHz4MtcIQ/PX45TVOMni5jrFydp//ZBPEZFOvh+oaCEufB7pciQ8CYxv2VoxwqVE8gHldjF'
        'HWum89v5iTq1Uk/4QVRKgbETi19+h/RoYFVpOy0MotC0uY5s+1bcGTobCA4k8Q4H/kbOB9nKgTb1fm4EtS/3dTwJAn3PEBAFtkjZ'
        '9Il4rzY=',
        '{"created":"2026-12-'
        '22T04:58:24.165508+05:30","username":"test","hostname":"test","kdf":"scrypt","N":2,"r":1,"p":1,"salt'
        '":"/EhH+5A6XEwSuZqxCH85KpOYut+Do6jDWtXJB5lexmjxI2jhkOvQtWwWzYJgFanoDX0I3u95271ETcL7PLSV8Q==","data":'
        '"VU62e+4Wa92kvm8w/p4G6XspmLb/InKqdWgpWZ/DM/osWbCBXcHRigdC+fqHJ+J34nALFt92vWroaiQsb3OScq8Sya1DVnmEbgf'
        '13vUEaeMTnwuKsrBo35mvBHLiSUrDlUCUyB1KFj0tTuokdpFM3RoyJVLkoX7UpScDEawiys0U7dkO35SdjM72yTp722mWdIXkoBb'
        'xzkBD7l9TRG5RYA=="}',
    ),
    "shared": (
        'yq7O/0i96IfLMOV7ER0fEBbJPqeqf2bKAIe5u0E7ggNW7b6HDabJMQu5qKtHtWV+Rq+GgHEPCkKQ4+jSXCpBfvSi1Js5MctbrXms'
        'rVPe5k19gmNKVDJrOYLIPXjtNj3CDqd2W47MB1s3UpyCFujQwtuYNyJC6Ku1OpL8s0R12ai7+EFVZ865m6Wzq4T3KDXI+YrM3ipk'
        'iqdHxes=',
        '{"created":"2026-12-'
        '22T04:58:28.46258+05:30","username":"test","hostname":"test","kdf":"scrypt","N":2,"r":1,"p":1,"salt"'
        ':"TSOyLEDaG8eXC2SyTVTI/DMjfF1qLUfw6VTV0KovGRoGzROvsWHB1t4a55wTuWkc/60WNJzeddAr9Q2vKlaZUg==","data":"'
        'tI8t0u0Eeqt0P7JRwqiQOjelus3rLOSNYohOBZvK2gxl70FId41VS/oFQOzs/5JvKpD1vT+cYU6ss7rcxLdUYe8AGht0zk044jR3'
        'ZZQ1mEug5FxpMyXXTmE2rs1GXE8FOw3QvvMNxLzEF3V0H9pNxn69fU4vYnxplbfbCpX/iqI+J06YtC9JA2u3ipkxmJCXciUeH2S0'
        'cbslu0UbbHoLFQ=="}',
    ),
}


def create_repository(path, name):
    config, key = REPOSITORIES[name]
    for folder in ("data", "index", "keys", "locks", "snapshots"):
        (path / folder).mkdir(parents=True)
    (path / "config").write_bytes(base64.b64decode(config))
    (path / "keys" / hashlib.sha256(key.encode()).hexdigest()).write_text(key)


def session_id(number):
    return f"{number:08d}-1111-4111-8111-111111111111"


class Device:
    """A machine of its own: harness home, state folder and configuration."""

    def __init__(self, root, name, excluded=()):
        self.home, self.state = root / name / "claude", root / name / "state"
        self.home.mkdir(parents=True)
        aa.write_json(self.home / "settings.json", {"cleanupPeriodDays": 3650})
        create_repository(self.state / "repository", "local")
        self.path = self.state / "config.json"
        self.save({
            **aa.default_config(self.state), "password_command": "echo local", "legacy_indexes": [],
            "excluded_workspaces": list(excluded), "sources": {
                "claude": {"root": str(self.home), "paths": ["projects", "history.jsonl"], "sqlite": []}},
        })

    def save(self, config):
        aa.write_json(self.path, config)

    @property
    def config(self):
        return aa.load_config(self.path)

    @property
    def identity(self):
        return storage.device_identity(self.config)

    def write(self, number, text, workspace="/work/app"):
        folder = self.home / "projects" / workspace.replace("/", "-")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{session_id(number)}.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "sessionId": session_id(number), "cwd": workspace, "timestamp": "2026-12-01T00:00:00Z",
                "message": {"role": "user", "content": text},
            }) + "\n")
        return path

    def found(self, query):
        return {hit["session_id"]: hit for hit in aa.search_archive(self.config, f'"{query}"')}


def output(function, *args):
    with mock.patch.object(common, "progress"):
        return function(*args)


@unittest.skipUnless(shutil.which("restic"), "restic is not installed")
class SharedSessionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name).resolve()
        self.shared = self.root / "shared"

    def connect(self, device):
        if not self.shared.exists():
            create_repository(self.shared, "shared")
        return output(offsite.configure_offsite, device.path, str(self.shared), "echo shared")

    def restic(self, device, *args):
        return storage.restic(device.config, [*args, "--no-lock"], offsite=True).stdout

    def share(self, device, files, removed=()):
        """Push a small stage by hand, one real snapshot per call."""
        stage = self.root / device.identity / "stage"
        for relative, text in files.items():
            path = stage / "data" / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        for relative in removed:
            (stage / "data" / relative).unlink()
        return offsite.push(device.config, stage, common.capture_id(), offsite.snapshots(device.config))

    def fetch(self, device, known):
        output(offsite.fetch, device.config, offsite.snapshots(device.config), known)

    def held(self, device, other):
        folder = device.state / "devices" / other.identity / "data"
        return {path.relative_to(folder).as_posix(): path.read_text() for path in folder.rglob("*") if path.is_file()}

    def test_backups_exchange_sessions_and_leave_the_rest_at_home(self):
        mac, pc = Device(self.root, "mac", excluded=["/work/private"]), Device(self.root, "pc")
        mac.write(1, "written on the mac")
        mac.write(2, "secret plan", workspace="/work/private")
        (mac.home / "history.jsonl").write_text('{"display": "a local prompt"}\n')
        pc.write(3, "written on the pc")
        self.connect(mac)
        self.assertEqual(output(capture.backup_archive, mac.config, "test")["status"], "ok")
        self.assertEqual(list(self.connect(pc)["other_devices"]), [mac.identity])

        result = output(capture.backup_archive, pc.config, "test")
        self.assertEqual((result["status"], result["pulled"][mac.identity]["files_indexed"]), ("ok", 1))
        hit = pc.found("written on the mac")[session_id(1)]
        self.assertEqual(json.loads(pathlib.Path(hit["raw_path"]).read_text())["message"]["content"], "written on the mac")
        for coordinate in (hit["hit_id"], f"{hit['raw_path']}:1"):
            self.assertIn("written on the mac", aa.indexed_context(pc.config, coordinate))
        self.assertIn(mac.identity, (pc.state / "START_HERE.md").read_text())
        viewer = Registry(pc.config)
        self.assertEqual({source.owner: source.storage for source in viewer.sources.values()},
                         {session_id(1): "shared", session_id(3): "live"})

        self.assertEqual(list(output(offsite.pull, mac.config)), [pc.identity])
        self.assertIn(session_id(3), mac.found("written on the pc"))
        self.assertEqual(output(offsite.pull, mac.config), {}, "nothing new, nothing to do")

        shared = self.restic(mac, "ls", "--recursive", offsite.snapshots(mac.config)[0]["id"])
        self.assertIn(session_id(1), shared)
        for private in ("work-private", session_id(2), "history.jsonl", "catalog.sqlite", "settings"):
            self.assertNotIn(private, shared)
        self.assertEqual(pc.found("secret plan"), {})

        before = len(offsite.snapshots(pc.config))
        again = output(capture.capture, pc.config, "test")
        self.assertEqual((again["status"], len(offsite.snapshots(pc.config))), ("complete", before))

    def test_this_devices_own_exclusions_apply_to_pulled_sessions_too(self):
        mac, pc = Device(self.root, "mac", excluded=["/work/private"]), Device(self.root, "pc")
        self.connect(mac)
        self.connect(pc)

        def event(text, workspace):
            return json.dumps({"sessionId": session_id(7), "cwd": workspace, "timestamp": "2026-12-01T00:00:00Z",
                               "message": {"role": "user", "content": text}}) + "\n"

        name = f"claude/projects/-work/{session_id(7)}.jsonl"
        self.share(pc, {name: event("public words", "/work/app")})
        output(offsite.pull, mac.config)
        with contextlib.closing(aa.connect_catalog(mac.config)) as conn:
            self.assertEqual([json.loads(row[0]) for row in conn.execute("SELECT workspaces_json FROM transcript_workspaces")],
                             [["/work/app"]])
        with mock.patch("privacy_filter.scan_transcript_workspaces", side_effect=AssertionError("read it again")):
            self.assertIn(session_id(7), mac.found("public words"))
        self.share(pc, {name: event("public words", "/work/app") + event("secret words", "/work/private")})
        output(offsite.pull, mac.config)
        self.assertEqual((mac.found("secret words"), mac.found("public words")), ({}, {}))

    def test_a_pull_misses_no_session_deleted_or_compressed_in_between(self):
        mac, pc = Device(self.root, "mac"), Device(self.root, "pc")
        self.connect(mac)
        self.connect(pc)
        projects, rollout = "claude/projects/-work", "codex/sessions/2026/r.jsonl"
        self.share(mac, {f"{projects}/kept.jsonl": "1", f"{projects}/early [1] $HOME *.jsonl": "early", rollout: "text"})
        self.share(mac, {f"{projects}/kept.jsonl": "12", f"{projects}/short.jsonl": "short"},
                   removed=[f"{projects}/early [1] $HOME *.jsonl"])
        first = self.share(mac, {f"{projects}/kept.jsonl": "123"}, removed=[f"{projects}/short.jsonl"])
        self.fetch(pc, {})
        expected = {f"{projects}/kept.jsonl": "123", f"{projects}/early [1] $HOME *.jsonl": "early",
                    f"{projects}/short.jsonl": "short", rollout: "text"}
        self.assertEqual(self.held(pc, mac), expected)

        self.share(mac, {f"{projects}/kept.jsonl": "1234", f"{projects}/brief.jsonl": "brief", f"{rollout}.zst": "packed"},
                   removed=[rollout])
        self.share(mac, {f"{projects}/last.jsonl": "last"}, removed=[f"{projects}/brief.jsonl", f"{projects}/kept.jsonl"])
        self.fetch(pc, {mac.identity: first})
        del expected[rollout]
        self.assertEqual(self.held(pc, mac), {
            **expected, f"{projects}/kept.jsonl": "1234", f"{projects}/brief.jsonl": "brief",
            f"{projects}/last.jsonl": "last", f"{rollout}.zst": "packed",
        })

    def test_a_first_pull_skips_what_this_device_shares_itself(self):
        mac, pc = Device(self.root, "mac"), Device(self.root, "pc")
        self.connect(mac)
        self.connect(pc)
        same = {"claude/projects/-work/copied.jsonl": "same", "claude/projects/-work/continued.jsonl": "start"}
        self.share(mac, same)
        self.share(pc, {**same, "claude/projects/-work/continued.jsonl": "start and more", "claude/projects/-work/pc.jsonl": "pc"})
        self.fetch(mac, {})
        self.assertEqual(self.held(mac, pc), {
            "claude/projects/-work/continued.jsonl": "start and more", "claude/projects/-work/pc.jsonl": "pc"})
        with mock.patch.object(offsite, "MAX_LISTED", 0):  # A long list falls back to a full pass.
            self.fetch(mac, {})
        self.assertIn("claude/projects/-work/copied.jsonl", self.held(mac, pc))

    def test_an_unreachable_folder_fails_neither_capture_nor_backup(self):
        mac = Device(self.root, "mac")
        mac.write(1, "still captured")
        self.connect(mac)
        shutil.rmtree(self.shared)
        result = output(capture.backup_archive, mac.config, "test")
        self.assertEqual((result["status"], result["capture"]["status"]), ("ok", "local_complete_offsite_failed"))
        self.assertTrue(any("sharing with the other devices failed" in text for text in result["capture"]["warnings"]))
        self.assertIn("the next backup retries it", result["pulled"]["error"])
        self.assertIn(session_id(1), mac.found("still captured"))

    def test_an_interrupted_upload_continues_with_the_next_capture(self):
        mac, pc = Device(self.root, "mac"), Device(self.root, "pc")
        mac.write(1, "written on the mac")
        self.connect(mac)
        self.connect(pc)
        with mock.patch.object(offsite, "push", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            output(capture.capture, mac.config, "test")
        self.assertEqual(list((mac.state / "staging").iterdir()), [])
        self.assertIn(session_id(1), mac.found("written on the mac"))
        result = output(capture.capture, mac.config, "test")
        self.assertEqual((result["status"], result["counts"].get("changed", 0), result["warnings"]), ("complete", 0, []))

        pc.write(2, "written on the pc")  # The daily job exchanges sessions just like a manual backup.
        with mock.patch.object(schedule, "power_eligible", return_value=(True, "test")):
            scheduled = output(schedule.run_scheduled, pc.config)
        self.assertEqual((scheduled["status"], list(scheduled["pulled"])), ("complete", [mac.identity]))
        self.assertEqual(list(output(offsite.pull, mac.config)), [pc.identity])

    def test_connecting_asks_for_one_password_and_keeps_only_a_working_one(self):
        mac, pc = Device(self.root, "mac"), Device(self.root, "pc")

        def connect(device, *typed):
            with mock.patch.object(offsite.getpass, "getpass", side_effect=typed):
                return output(offsite.configure_offsite, device.path, str(self.shared))

        with self.assertRaisesRegex(RuntimeError, "passwords differ"):
            connect(mac, "correct horse", "corect horse")
        self.assertFalse(self.shared.exists())
        self.assertTrue(connect(mac, "correct horse", "correct horse")["created"])
        with self.assertRaisesRegex(RuntimeError, "wrong password"):
            connect(pc, "guess")
        self.assertFalse(offsite.enabled(pc.config))
        self.assertEqual([path.name for path in pc.state.glob("offsite-password*")], [])
        self.assertFalse(connect(pc, "correct horse")["created"])
        with self.assertRaisesRegex(RuntimeError, "wrong password"):
            connect(pc, "typo on a second run")
        self.assertEqual(offsite.snapshots(pc.config), [], "the first connection still works")
        self.assertEqual((pc.state / "offsite-password").stat().st_mode & 0o777, 0o600)


class SharedFolderTests(unittest.TestCase):
    def test_every_searchable_folder_is_shared_and_only_those(self):
        self.assertEqual(offsite.SHARED_FOLDERS, [
            "data/antigravity", "data/claude/projects", "data/codex/archived_sessions", "data/codex/sessions",
            "data/kimi/sessions", "data/muse/sessions", "data/pi/sessions",
        ])

    def test_an_old_restic_is_refused_before_anything_is_written(self):
        with tempfile.TemporaryDirectory() as temp:
            mac = Device(pathlib.Path(temp), "mac")
            old = subprocess.CompletedProcess([], 0, "restic 0.16.4 compiled with go1.22.2 on linux/amd64\n", "")
            with mock.patch.object(storage, "restic", return_value=old), self.assertRaisesRegex(RuntimeError, "0.19 or newer"):
                offsite.configure_offsite(mac.path, "/anywhere", "echo shared")
            self.assertFalse(offsite.enabled(mac.config))

    def test_a_raw_file_and_its_indexed_path_convert_both_ways(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            config = {"state_root": str(root / "state"), "sources": {
                "codex": {"root": str(root / "codex")}, "claude": {"root": str(root / "claude")}}}
            for harness, relpath, name in (
                ("claude", "projects/a/x.jsonl", "claude/projects/a/x.jsonl"),
                ("codex", "sessions/r.jsonl", "codex/sessions/r.jsonl.zst"),
                ("codex", "devices/pc-0123456789abcdef/data/codex/sessions/r.jsonl",
                 "state/devices/pc-0123456789abcdef/data/codex/sessions/r.jsonl.zst"),
            ):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
                self.assertEqual(configuration.raw_path(config, harness, relpath), path)
                self.assertEqual(configuration.raw_coordinate(config, path), (harness, relpath))
            self.assertIsNone(configuration.raw_coordinate(config, root / "elsewhere/x.jsonl"))


if __name__ == "__main__":
    unittest.main()
