"""One restic repository shared by all devices: each adds its own sessions and pulls in the others'."""

from __future__ import annotations

import concurrent.futures
import contextlib
import getpass
import json
import pathlib
import re
import shlex
import shutil
import sqlite3
import subprocess
from typing import Any, Dict, List, NamedTuple, Optional, Sequence

import reasoning_index

from . import catalog, common as utils, config as configuration, indexing, reports, storage

# Devices share what search reads. Settings, prompt histories and app databases stay at home, except
# Antigravity's: the workspace and title of each session are only there, already filtered like the rest.
SHARED_FOLDERS = sorted({
    f"data/{folder}" if harness == "antigravity" else f"data/{folder}/{subfolder}"
    for harness, folder, subfolder in indexing.TRANSCRIPT_ROOTS if folder != "hook_inbox"
})
# restic compares every path with every listed one, so past this many a full pass is faster.
MAX_LISTED = 2000


class Pulled(NamedTuple):
    device: str
    snapshot: str
    shared_utc: str
    paths: Optional[List[str]]  # The files that changed, or None for all of them.


def enabled(config: Dict[str, Any]) -> bool:
    return bool((config.get("offsite") or {}).get("enabled"))


def _list(config: Dict[str, Any], check: bool = True) -> subprocess.CompletedProcess:
    try:  # restic itself would keep retrying an unreachable server for fifteen minutes.
        return storage.restic(
            config, ["snapshots", "--json", "--no-lock", "--host", ""], offsite=True, check=check, timeout=60,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("the shared folder did not answer within a minute") from None


def snapshots(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every device's snapshots, oldest first."""
    return sorted(json.loads(_list(config).stdout or "[]"), key=lambda row: str(row["time"]))


def configure_offsite(
    config_path: pathlib.Path, repository: str, password_command: Optional[str] = None,
) -> Dict[str, Any]:
    """Connect this device to the shared folder, creating it for the first one. Uploads nothing yet."""
    repository = repository.strip()
    if not repository:
        raise RuntimeError("offsite repository must not be empty")
    config = configuration.load_config(config_path)
    version = re.search(r"restic (\d+)\.(\d+)", storage.restic(config, ["version"]).stdout or "")
    if not version or (int(version[1]), int(version[2])) < (0, 19):
        raise RuntimeError("sharing needs restic 0.19 or newer: https://github.com/restic/restic/releases")
    environment = {}
    if repository.startswith("rclone:"):
        rclone = shutil.which("rclone")
        if not rclone:
            raise RuntimeError("rclone is not installed: https://rclone.org/install/")
        # Scheduled runs start with a minimal PATH. One request per file is the fastest upload to a drive.
        environment = {
            "PATH": f"{pathlib.Path(rclone).parent}:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "RCLONE_DRIVE_CHUNK_SIZE": "64M",
        }
    kept = configuration.state_root(config) / "offsite-password"
    typed = kept.with_suffix(".typed")
    password = "" if password_command else getpass.getpass("Password for the shared folder, the same on every device: ")
    if not password_command and not password:
        raise RuntimeError("the password must not be empty")
    candidate = {**config, "offsite": {
        "enabled": True, "repository": repository, "environment": environment,
        "password_command": password_command or f"cat {shlex.quote(str(typed))}",
    }}
    try:
        if password:
            utils.atomic_write(typed, (password + "\n").encode("utf-8"), 0o600)
        probe = _list(candidate, check=False)
        created = probe.returncode == 10
        if created:
            if password and getpass.getpass("No device shares there yet. Repeat the password to start: ") != password:
                raise RuntimeError("the two passwords differ; nothing was created")
            storage.restic(candidate, ["init"], offsite=True)
        elif probe.returncode == 12:
            raise RuntimeError("wrong password for this shared folder")
        elif probe.returncode:
            raise RuntimeError(f"cannot open the shared folder: {utils.compact(probe.stderr or probe.stdout, 2000)}")
        if password:
            typed.replace(kept)
            candidate["offsite"]["password_command"] = f"cat {shlex.quote(str(kept))}"
    finally:
        if typed.exists():
            typed.unlink()
    utils.write_json(config_path, candidate)
    others = {row["hostname"]: row["time"] for row in ([] if created else json.loads(probe.stdout or "[]"))}
    others.pop(storage.device_identity(config), None)
    return {
        "repository": repository, "created": created, "this_device": storage.device_identity(config),
        "other_devices": others, "shares": SHARED_FOLDERS,
        "never_shares": config.get("excluded_workspaces") or "nothing is excluded on this device",
        "next": "agent-archive backup uploads this device's sessions and pulls in the others'",
    }


def push(
    config: Dict[str, Any], stage: pathlib.Path, current_capture: str, listed: Sequence[Dict[str, Any]],
) -> Optional[str]:
    """Upload this device's new sessions from a stage, which never holds an excluded workspace."""
    own = [row["id"] for row in listed if row["hostname"] == storage.device_identity(config)]
    folders = [folder for folder in SHARED_FOLDERS if (stage / folder).is_dir()]
    if not folders:
        return None
    return storage.backup_stage(
        config, stage, current_capture, parent=own[-1] if own else "", paths=folders, offsite=True,
    )


def known_snapshots(conn: sqlite3.Connection) -> Dict[str, str]:
    """The snapshot of each other device that is already searchable here."""
    return {row["device"]: row["snapshot"] for row in conn.execute("SELECT device,snapshot FROM devices")}


def fetch(config: Dict[str, Any], listed: Sequence[Dict[str, Any]], known: Dict[str, str]) -> List[Pulled]:
    """Bring the local copy of every other device's sessions up to its newest snapshot."""
    devices: Dict[str, List[Dict[str, Any]]] = {}
    for row in listed:
        if re.fullmatch(r"[A-Za-z0-9._-]{8,96}", str(row.get("hostname"))):  # It names a folder here.
            devices.setdefault(row["hostname"], []).append(row)
    mine = [row["id"] for row in devices.pop(storage.device_identity(config), [])]
    pulled = []
    for device, rows in sorted(devices.items()):
        ids = [row["id"] for row in rows]
        folder = configuration.state_root(config) / "devices" / device
        last = known.get(device) if folder.is_dir() else None
        new = ids[ids.index(last) + 1:] if last in ids else ids
        if new:
            utils.progress(f"pull: fetching new sessions from {device}")
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            # A first pull compares with what this device shares, so its own sessions never come back.
            paths = _restore(config, folder, last if last in ids else mine[-1] if mine else "", new)
            pulled.append(Pulled(device, new[-1], rows[-1]["time"], paths))
    return pulled


def _restore(config: Dict[str, Any], folder: pathlib.Path, base: str, new: Sequence[str]) -> Optional[List[str]]:
    """Restore what the newest snapshot holds and `base` does not, and name it unless it is everything.

    A session its device deleted between two new snapshots comes from the last one that still holds it.
    """
    def changes(pair: Sequence[str]) -> Dict[str, str]:
        lines = storage.restic(config, ["diff", "--json", "--no-lock", *pair], offsite=True).stdout.splitlines()
        rows = [json.loads(line) for line in lines]
        return {row["path"]: row["modifier"] for row in rows if not row.get("path", "/").endswith("/")}

    def restore(snapshot: str, paths: Sequence[str] = ()) -> None:
        storage.restore_files(config, snapshot, paths, folder, offsite=True)

    pairs = [*zip(new, new[1:]), *([(base, new[-1])] if base else [])]
    gone: Dict[str, str] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        compared = list(pool.map(changes, pairs))
        wanted = [path for path, modifier in compared.pop().items() if modifier != "-"] if base else []
        for older, found in zip(new, compared):
            for path, modifier in found.items():
                if modifier != "-":
                    gone.pop(path, None)
                elif f"{path}.zst" not in found:  # Codex only compressed it.
                    gone[path] = older
        batches = {snapshot: [path for path, held in gone.items() if held == snapshot] for snapshot in gone.values()}
        everything = not base or len(wanted) > MAX_LISTED
        if everything:
            restore(new[-1])
        elif wanted:
            batches[new[-1]] = wanted
        for done in [pool.submit(restore, snapshot, paths) for snapshot, paths in batches.items()]:
            done.result()
    for packed in (folder / "data" / "codex").rglob("*.jsonl.zst"):
        with contextlib.suppress(FileNotFoundError):
            packed.with_suffix("").unlink()  # The copy from before Codex compressed it.
    return None if everything else [*wanted, *gone]


def index(config: Dict[str, Any], conn: sqlite3.Connection, pulled: Sequence[Pulled]) -> Dict[str, Any]:
    """Make fetched sessions searchable. Only then does the next pull start from their snapshot."""
    result = {}
    for device, snapshot, shared_utc, paths in pulled:
        utils.progress(f"pull: indexing new sessions from {device}")
        folder = configuration.state_root(config) / "devices" / device
        source = f"{device}@{snapshot[:8]}"
        entries = None
        if paths is not None and not indexing.outdated(conn, device):
            entries = [
                (*path.split("/", 3)[2:], str(folder / path[1:]), (folder / path[1:]).lstat())
                for path in paths if (folder / path[1:]).exists()
            ]
        counts = indexing.index_capture(config, conn, folder, source, [], stage_entries=entries, device=device)
        reasoning_index.index_stage(conn, folder, source, stage_entries=entries, device=device)
        conn.execute(
            "INSERT OR REPLACE INTO devices(device,snapshot,shared_utc,pulled_utc) VALUES(?,?,?,?)",
            (device, snapshot, shared_utc, utils.utc_now()),
        )
        conn.commit()
        result[device] = {"shared_utc": shared_utc, "files_indexed": counts["files_scanned"]}
    if pulled:
        indexing.merge_fulltext(conn)
        reports.render_start_here(config, conn)
    return result


def pull(config: Dict[str, Any]) -> Dict[str, Any]:
    """Fetch and index what the other devices shared since the last pull."""
    if not enabled(config):
        raise RuntimeError("this device is not connected to a shared folder yet; run configure-offsite first")
    with contextlib.closing(catalog.connect_catalog(config)) as conn:
        return index(config, conn, fetch(config, snapshots(config), known_snapshots(conn)))
