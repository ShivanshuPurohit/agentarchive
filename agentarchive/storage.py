"""Local storage, locking, restic operations, and snapshot verification."""

from __future__ import annotations

import concurrent.futures
import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import pathlib
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from . import common as utils, config as configuration
from .common import KEYCHAIN_ACCOUNT, KEYCHAIN_SERVICE, MACOS

_CLONEFILE_API: Optional[Any] = None
_CLONEFILE_LOCK = threading.Lock()


def _macos_clonefile(source: pathlib.Path, destination: pathlib.Path) -> bool:
    """Atomic kernel APFS clone of a file or whole directory tree (CLONE_NOFOLLOW=1)."""
    global _CLONEFILE_API
    if not MACOS:
        return False
    if _CLONEFILE_API is None:
        with _CLONEFILE_LOCK:
            if _CLONEFILE_API is None:
                try:
                    libc = ctypes.CDLL(None, use_errno=True)
                    fn = libc.clonefile
                    fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
                    fn.restype = ctypes.c_int
                    _CLONEFILE_API = fn
                except (AttributeError, OSError):
                    _CLONEFILE_API = False
    if not _CLONEFILE_API:
        return False
    return _CLONEFILE_API(os.fsencode(source), os.fsencode(destination), 1) == 0


@contextlib.contextmanager
def exclusive_lock(config: Dict[str, Any], wait: bool = True) -> Iterator[None]:
    path = configuration.state_root(config) / "capture.lock"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a+") as handle:
        operation = fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB)
        try:
            fcntl.flock(handle.fileno(), operation)
        except BlockingIOError:
            raise RuntimeError("another archive operation is already running")
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def keychain_has_password(config: Optional[Dict[str, Any]] = None) -> bool:
    config = config or {}
    result = utils.run(
        [
            "/usr/bin/security",
            "find-generic-password",
            "-a",
            config.get("keychain_account", KEYCHAIN_ACCOUNT),
            "-s",
            config.get("keychain_service", KEYCHAIN_SERVICE),
        ],
        check=False,
    )
    return result.returncode == 0


def ensure_keychain_password(config: Optional[Dict[str, Any]] = None) -> None:
    """Create the local repository's random password: in the login Keychain, or a private file off macOS."""
    config = config or {}
    if not MACOS:
        path = configuration.state_root(config) / "repository-password"
        if not path.exists():
            utils.atomic_write(path, (secrets.token_urlsafe(64) + "\n").encode("ascii"))
        return
    if keychain_has_password(config):
        return
    password = secrets.token_urlsafe(64)
    result = subprocess.run(
        [
            "/usr/bin/security",
            "add-generic-password",
            "-a",
            config.get("keychain_account", KEYCHAIN_ACCOUNT),
            "-s",
            config.get("keychain_service", KEYCHAIN_SERVICE),
            "-w",
            password,
            "-U",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"unable to store restic password in login Keychain: {result.stderr}")


def restic_env(config: Dict[str, Any], offsite: bool = False) -> Dict[str, str]:
    env = os.environ.copy()
    if offsite:
        target = config.get("offsite") or {}
        env["RESTIC_REPOSITORY"] = str(target.get("repository") or "")
        command = str(target.get("password_command") or config["password_command"])
        # The network is slower than any compressor, and cloud drives are slow per file.
        env.update({"RESTIC_HOST": device_identity(config), "RESTIC_COMPRESSION": "max", "RESTIC_PACK_SIZE": "64"})
        env.update({str(key): str(value) for key, value in (target.get("environment") or {}).items()})
    else:
        env["RESTIC_REPOSITORY"] = str(config["local_repository"])
        command = str(config["password_command"])
        env["RESTIC_HOST"] = str(config.get("restic_host") or "agentarchive")
    env["RESTIC_PASSWORD_COMMAND"] = command
    env["RESTIC_CACHE_DIR"] = str(configuration.state_root(config) / "restic-cache")
    return env


def restic(
    config: Dict[str, Any], args: Sequence[str], *, cwd: Optional[pathlib.Path] = None, offsite: bool = False,
    check: bool = True, timeout: Optional[int] = None,
) -> subprocess.CompletedProcess:
    binary = str(config["restic_binary"])
    env = restic_env(config, offsite)
    if args[0] == "check":
        # With more threads restic's check mostly waits on kernel locks and gets slower.
        env.setdefault("GOMAXPROCS", str(min(4, os.cpu_count() or 1)))
    return utils.run([binary] + list(args), cwd=cwd, env=env, check=check, capture=True, timeout=timeout)


def restic_repository_check(
    config: Dict[str, Any],
    args: Sequence[str],
) -> Tuple[subprocess.CompletedProcess, Optional[str]]:
    """Run a repository check, removing only Restic-classified stale locks once."""
    if not args or args[0] != "check":
        raise ValueError("restic_repository_check requires a check command")
    checked = restic(config, args, check=False)
    if checked.returncode != 11:
        return checked, None
    unlocked = restic(config, ["unlock"], check=False)
    unlock_detail = utils.compact(
        (unlocked.stdout or "") + " " + (unlocked.stderr or ""),
        1000,
    ) or "restic unlock produced no output"
    if unlocked.returncode != 0:
        return checked, f"stale-lock recovery failed: {unlock_detail}"
    retried = restic(config, args, check=False)
    return retried, f"stale-lock recovery attempted: {unlock_detail}"


def ensure_repository(config: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    probe = restic(config, ["snapshots", "--json"], check=False)
    if probe.returncode == 0:
        try:
            rows = json.loads(probe.stdout or "[]")
            if isinstance(rows, list):
                return [row for row in rows if isinstance(row, dict)]
        except Exception:
            pass
        return None
    init = restic(config, ["init"], check=False)
    if init.returncode != 0:
        raise RuntimeError(utils.compact(init.stderr or init.stdout or "restic init failed", 4000))
    return []


def restic_snapshot_inventory(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    result = restic(config, ["snapshots", "--json"], check=False)
    if result.returncode != 0:
        raise RuntimeError(
            utils.compact(result.stderr or result.stdout or "restic snapshot inventory failed", 4000)
        )
    try:
        rows = json.loads(result.stdout or "[]")
    except Exception as exc:
        raise RuntimeError(f"restic returned invalid snapshot JSON: {exc!r}") from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RuntimeError("restic returned a non-list snapshot inventory")
    return rows


def restore_files(
    config: Dict[str, Any], snapshot: str, paths: Sequence[str], target: pathlib.Path, *, offsite: bool = False,
) -> None:
    """Restore the named files of a snapshot under `target`, or all of it, skipping what is already there."""
    args = ["restore", snapshot, "--no-lock", "--target", str(target), "--overwrite", "if-changed", "--exclude-xattr", "*"]
    with tempfile.NamedTemporaryFile("w", encoding="utf-8") as listed:
        if paths:  # restic reads each line as a pattern and expands variables in it.
            listed.writelines(re.sub(r"([\\*?\[])", r"\\\1", path).replace("$", "$$") + "\n" for path in paths)
            listed.flush()
            args += ["--include-file", listed.name]
        restic(config, args, offsite=offsite)


def copy_clone(source: pathlib.Path, destination: pathlib.Path, warnings: List[str]) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if source.is_symlink():
        destination.symlink_to(os.readlink(str(source)))
        return
    if not destination.exists() and not destination.is_symlink() and _macos_clonefile(source, destination):
        return
    if MACOS or source.is_dir():  # Elsewhere one file copies faster without starting a program.
        command = ["/bin/cp", "-c", "-p", *(["-R"] if source.is_dir() else [])] if MACOS else ["cp", "-a", "--reflink=auto"]
        result = utils.run([*command, str(source), str(destination)], check=False)
        if result.returncode == 0:
            return
        warnings.append(f"copying reported an issue for {source}: {utils.compact(result.stderr, 500)}")
        if destination.exists() or destination.is_symlink():
            return
    if source.is_dir():
        shutil.copytree(source, destination, symlinks=True, copy_function=shutil.copy2)
    else:
        shutil.copy2(source, destination, follow_symlinks=False)


def remove_entry(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def refresh_clone(source: pathlib.Path, destination: pathlib.Path, warnings: List[str]) -> None:
    """Bring a staged copy up to date with its source, replacing only what changed.

    Everything else keeps its inode and times. New ones for every file would make
    restic store, and from then on check, every directory again in each snapshot.
    """
    def replace(source: str, destination: str) -> None:
        issues: List[str] = []
        copy_clone(pathlib.Path(source), pathlib.Path(destination), issues)
        if os.path.lexists(source):  # Live folders keep changing: a file gone meanwhile is no problem.
            warnings.extend(issues)

    def refresh(source: str, destination: str, wanted: os.stat_result, held: os.stat_result) -> None:
        if stat.S_ISDIR(wanted.st_mode) and stat.S_ISDIR(held.st_mode):
            with os.scandir(destination) as entries:
                staged = {entry.name: entry.stat(follow_symlinks=False) for entry in entries}
            with os.scandir(source) as entries:
                for entry in entries:
                    before = staged.pop(entry.name, None)
                    target = f"{destination}/{entry.name}"
                    try:
                        if before is None:
                            replace(entry.path, target)
                        else:
                            refresh(entry.path, target, entry.stat(follow_symlinks=False), before)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        warnings.append(f"kept the previous staged copy of {entry.path}: {exc}")
            for name in staged:
                remove_entry(f"{destination}/{name}")
            if held.st_mode != wanted.st_mode:
                os.chmod(destination, stat.S_IMODE(wanted.st_mode))
        # Every change to a source moves its ctime past the moment it was staged,
        # including one that restores the old size and modification time.
        elif (held.st_mode, held.st_size, held.st_mtime_ns) != (wanted.st_mode, wanted.st_size, wanted.st_mtime_ns) \
                or wanted.st_ctime_ns >= held.st_ctime_ns:
            remove_entry(destination)
            replace(source, destination)

    if os.path.lexists(destination):
        refresh(str(source), str(destination), os.lstat(source), os.lstat(destination))
    else:
        copy_clone(source, destination, warnings)


def device_identity(config: Dict[str, Any]) -> str:
    """Return a stable opaque ID for this installation, never just a hostname."""
    path = configuration.state_root(config) / "device-id"
    if path.is_file():
        value = path.read_text(encoding="ascii", errors="strict").strip()
        if re.fullmatch(r"[A-Za-z0-9._-]{8,96}", value):
            return value
        raise RuntimeError(f"invalid AgentArchive device identity: {path}")
    try:
        hostname = os.uname().nodename
    except (AttributeError, OSError):
        hostname = "device"
    label = re.sub(r"[^A-Za-z0-9._-]+", "-", hostname).strip("-._") or "device"
    value = f"{label[:40]}-{uuid.uuid4().hex[:16]}"
    utils.atomic_write(path, (value + "\n").encode("ascii"), 0o600)
    return value


def clear_sqlite_temp_sidecars(database: pathlib.Path, require_empty_journal: bool = False) -> None:
    for suffix in ("-wal", "-journal", "-shm"):
        sidecar = pathlib.Path(str(database) + suffix)
        if not sidecar.exists():
            continue
        if require_empty_journal and suffix in ("-wal", "-journal") and sidecar.stat().st_size:
            raise RuntimeError(f"non-empty temporary SQLite journal remains: {sidecar}")
        sidecar.unlink()


def _sqlite_cli_backup(
    source: pathlib.Path, temp: pathlib.Path, destination: pathlib.Path, times: Tuple[int, int],
) -> Tuple[bool, str]:
    quoted = str(temp).replace("'", "''")
    program = "/usr/bin/sqlite3" if MACOS else shutil.which("sqlite3")
    if not program:
        return False, "the sqlite3 program is not installed"
    fallback = utils.run(
        [program, str(source), ".timeout 60000", f".backup '{quoted}'"],
        check=False,
    )
    if fallback.returncode == 0 and temp.is_file():
        check = utils.run(
            [program, str(temp), "PRAGMA journal_mode=DELETE; PRAGMA quick_check;"],
            check=False,
        )
        lines = [line.strip() for line in (check.stdout or "").splitlines() if line.strip()]
        if check.returncode == 0 and lines and lines[-1] == "ok":
            clear_sqlite_temp_sidecars(temp, require_empty_journal=True)
            os.chmod(temp, 0o600)
            os.utime(temp, ns=times)
            os.replace(temp, destination)
            return True, "ok-cli-fallback"
    return False, utils.compact(fallback.stderr or fallback.stdout, 500)


def _clone_database(src: sqlite3.Connection, source: pathlib.Path, temp: pathlib.Path) -> bool:
    """Clone a live database and then its log, or return False to copy it page by page.

    The open read transaction stops other processes from resetting the log, so
    the cloned log still holds every page the cloned database may be missing.
    """
    src.execute("BEGIN")
    try:
        src.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        wal, temp_wal = pathlib.Path(f"{source}-wal"), pathlib.Path(f"{temp}-wal")
        cloned = _macos_clonefile(source, temp) and (not wal.exists() or _macos_clonefile(wal, temp_wal))
    finally:
        src.rollback()
    if cloned:
        # A clone starts uncached and SQLite reads 4 KB at a time: one sequential
        # read first makes the integrity check, hash and upload run from memory.
        chunk = bytearray(1 << 23)
        with temp.open("rb", buffering=0) as handle:
            while handle.readinto(chunk):
                pass
    elif temp.exists():
        temp.unlink()
    return cloned


def _database_times(source: pathlib.Path) -> Tuple[int, int]:
    """Access and modification times, counting changes that are still only in the log."""
    infos = [path.stat() for path in (source, pathlib.Path(f"{source}-wal")) if path.exists()]
    return infos[0].st_atime_ns, max(info.st_mtime_ns for info in infos)


def sqlite_backup(source: pathlib.Path, destination: pathlib.Path) -> Tuple[bool, str]:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = destination.with_name(f".{destination.name}.tmp-{os.getpid()}")
    times = _database_times(source)  # Read first: a write during the copy must look new next time.
    if destination.is_file() and destination.stat().st_mtime_ns == times[1]:
        return True, "unchanged"
    for attempt in range(3):
        try:
            with contextlib.closing(sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=60)) as src:
                cloned = _clone_database(src, source, temp)
                with contextlib.closing(sqlite3.connect(str(temp), timeout=60)) as dst:
                    dst.execute("PRAGMA synchronous=OFF")
                    if not cloned:
                        dst.execute("PRAGMA journal_mode=OFF")
                        src.backup(dst, pages=16384, sleep=0.01)
                    dst.execute("PRAGMA journal_mode=DELETE")
                    result = dst.execute("PRAGMA quick_check").fetchone()
                    if not result or result[0] != "ok":
                        raise RuntimeError(f"quick_check returned {result}")
            clear_sqlite_temp_sidecars(temp, require_empty_journal=True)
            os.chmod(temp, 0o600)
            os.utime(temp, ns=times)
            os.replace(temp, destination)
            return True, "ok"
        except Exception as exc:
            if temp.exists():
                temp.unlink()
            clear_sqlite_temp_sidecars(temp)
            message = str(exc).lower()
            transient_lock = "locked" in message or "busy" in message
            if attempt == 2 or not transient_lock:
                # The bundled app may write a newer SQLite/WAL variant than the
                # system Python module understands.  Fall back immediately on
                # non-lock errors instead of sleeping through futile retries.
                ok, cli_detail = _sqlite_cli_backup(source, temp, destination, times)
                if ok:
                    return True, cli_detail
                if temp.exists():
                    temp.unlink()
                clear_sqlite_temp_sidecars(temp)
                if attempt == 2 or not transient_lock:
                    return False, f"{exc!r}; cli fallback: {cli_detail}"
            time.sleep(1 + attempt)
    return False, "unknown backup failure"


def parse_restic_snapshot(output: str) -> str:
    snapshot_id = ""
    for line in output.splitlines():
        try:
            value = json.loads(line)
        except Exception:
            continue
        if isinstance(value, dict) and value.get("snapshot_id"):
            snapshot_id = str(value["snapshot_id"])
    if not snapshot_id:
        try:
            value = json.loads(output)
            if isinstance(value, dict):
                snapshot_id = str(value.get("snapshot_id") or "")
        except Exception:
            pass
    return snapshot_id


def select_latest_capture_snapshot(snapshots: Sequence[Dict[str, Any]]) -> str:
    matching = [
        row for row in snapshots
        if isinstance(row, dict)
        and "agentarchive" in (row.get("tags") or [])
        and "local" in (row.get("tags") or [])
        and any(
            str(tag).startswith("capture-")
            for tag in (row.get("tags") or [])
        )
        and row.get("id")
    ]
    if not matching:
        return ""

    def capture_order(row: Dict[str, Any]) -> Tuple[str, str]:
        capture_tags = sorted(
            str(tag).removeprefix("capture-")
            for tag in (row.get("tags") or [])
            if str(tag).startswith("capture-")
        )
        return (
            capture_tags[-1] if capture_tags else "",
            str(row.get("time") or ""),
        )

    matching.sort(key=capture_order)
    return str(matching[-1]["id"])


def latest_restic_snapshot_id(config: Dict[str, Any]) -> str:
    result = restic(config, ["snapshots", "--json", "--tag", "agentarchive", "--tag", "local"], check=False)
    if result.returncode != 0:
        return ""
    try:
        snapshots = json.loads(result.stdout or "[]")
    except Exception:
        return ""
    if not isinstance(snapshots, list):
        return ""
    return select_latest_capture_snapshot(snapshots)


def backup_stage(
    config: Dict[str, Any],
    stage: pathlib.Path,
    current_capture: str,
    *,
    parent: Optional[str] = None,
    paths: Sequence[str] = ("data", "meta"),
    offsite: bool = False,
) -> str:
    """Snapshot a stage. The shared repository gets a new snapshot only when something changed."""
    args = [
        "backup",
        "--no-scan",
        "--json",
        "--tag",
        "agentarchive",
        "--tag",
        f"capture-{current_capture}",
        "--tag",
        "offsite" if offsite else "local",
        *(["--skip-if-unchanged"] if offsite else []),
    ]
    resolved_parent = latest_restic_snapshot_id(config) if parent is None else parent
    if resolved_parent:
        # APFS cp -c -p preserves mtime and size while assigning a fresh inode/ctime
        # in each capture stage; --ignore-inode lets restic skip unchanged files.
        args.extend(["--parent", resolved_parent, "--ignore-inode"])
    args.extend(paths)
    result = restic(config, args, cwd=stage, offsite=offsite, check=False)
    if result.returncode != 0 and resolved_parent and not offsite:
        # Parent metadata is only an optimization. A missing/pruned/incompatible
        # parent must never prevent a new content-addressed backup. The shared
        # parent was listed a moment ago: there it is the network that failed.
        retry_args = [value for value in args if value not in ("--parent", resolved_parent, "--ignore-inode")]
        result = restic(config, retry_args, cwd=stage, offsite=offsite, check=False)
    if result.returncode != 0:
        raise RuntimeError(utils.compact(result.stderr or result.stdout or "restic backup failed", 4000))
    snapshot = parse_restic_snapshot(result.stdout or "") or (resolved_parent if offsite else "")
    if not snapshot:
        raise RuntimeError("restic completed without returning a snapshot ID")
    return snapshot


def known_restic_snapshot_ids(config: Dict[str, Any]) -> set[str]:
    result = restic(config, ["snapshots", "--json"], check=False)
    if result.returncode != 0:
        raise RuntimeError(
            f"cannot prove staging coverage because restic snapshots are unavailable: "
            f"{utils.compact(result.stderr or result.stdout, 1000)}"
        )
    try:
        snapshots = json.loads(result.stdout or "[]")
    except Exception as exc:
        raise RuntimeError(f"restic returned invalid snapshot JSON: {exc!r}")
    if not isinstance(snapshots, list):
        raise RuntimeError("restic returned a non-list snapshot inventory")
    return {
        str(row["id"])
        for row in snapshots
        if isinstance(row, dict) and row.get("id")
    }


def snapshot_for_capture(config: Dict[str, Any], current_capture: str) -> str:
    result = restic(
        config,
        [
            "snapshots",
            "--json",
            "--tag",
            "agentarchive",
            "--tag",
            f"capture-{current_capture}",
            "--tag",
            "local",
        ],
        check=False,
    )
    if result.returncode != 0:
        return ""
    try:
        snapshots = json.loads(result.stdout or "[]")
    except Exception:
        return ""
    matching = [
        row
        for row in snapshots
        if isinstance(row, dict)
        and row.get("id")
        and f"capture-{current_capture}" in (row.get("tags") or [])
        and "local" in (row.get("tags") or [])
    ]
    matching.sort(key=lambda row: str(row.get("time") or ""))
    return str(matching[-1]["id"]) if matching else ""


def verify_snapshot_sentinel(
    config: Dict[str, Any],
    snapshot: str,
    capture: str,
    manifest_digest: str,
) -> Tuple[bool, str]:
    """Restore a snapshot's sentinel and platform metadata, and compare both with the capture."""
    def dump(name: str) -> subprocess.CompletedProcess:
        return restic(config, ["dump", "--no-lock", snapshot, f"/meta/{name}"], check=False)

    usual = "platform-metadata.jsonl"
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:  # Starting restic is most of each dump.
        dumped, platform = pool.map(dump, ("restore-sentinel.json", usual))
    if dumped.returncode != 0:
        return False, utils.compact(dumped.stderr or dumped.stdout, 1000) or "restore sentinel is unavailable"
    try:
        sentinel = json.loads(dumped.stdout or "{}")
    except Exception as exc:
        return False, f"invalid sentinel JSON: {exc!r}"
    if sentinel.get("capture_id") != capture or sentinel.get("manifest_sha256") != manifest_digest:
        return False, (
            f"sentinel mismatch: capture={sentinel.get('capture_id')!r}, "
            f"manifest={sentinel.get('manifest_sha256')!r}"
        )
    expected = str(sentinel.get("platform_metadata_sha256") or "")
    if not expected:
        return True, "ok"
    name = pathlib.PurePosixPath(str(sentinel.get("platform_metadata_path") or "")).name
    if not name:
        return False, "sentinel names no platform-metadata sidecar"
    if name != usual:
        platform = dump(name)
    if platform.returncode != 0:
        return False, utils.compact(platform.stderr or platform.stdout, 1000) or "platform-metadata sidecar is unavailable"
    restored = hashlib.sha256((platform.stdout or "").encode("utf-8")).hexdigest()
    if restored != expected:
        return False, f"platform-metadata digest mismatch: expected {expected}, got {restored}"
    return True, "ok"
