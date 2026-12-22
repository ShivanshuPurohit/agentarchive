"""Workspace privacy boundary shared by AgentArchive capture and viewing."""

from __future__ import annotations

import contextlib
import functools
import json
import pathlib
import re
from typing import Any, Dict, Iterable, Iterator, Optional, Sequence, Set, Tuple

from agentarchive import antigravity
from agentarchive.common import open_transcript, transcript_stat

# Any JSON key spelling cwd/project/workspace* with one or more \uXXXX escapes
# fits well within 20 units and ends with a quote + colon.
_ESCAPED_KEY_RE = re.compile(
    rb'"(?:[^"\\\n]|\\u[0-9a-fA-F]{4}){0,20}\\u[0-9a-fA-F]{4}(?:[^"\\\n]|\\u[0-9a-fA-F]{4}){0,20}"\s*:'
)


def _line_may_have_workspace(raw: bytes) -> bool:
    if b'"cwd"' in raw or b'"project"' in raw or b'"workspace' in raw:
        return True
    return b"\\u" in raw and _ESCAPED_KEY_RE.search(raw) is not None

def excluded_roots(config: Dict[str, Any]) -> Tuple[pathlib.Path, ...]:
    raw = tuple(
        value for value in config.get("excluded_workspaces", ())
        if isinstance(value, str) and value.strip()
    )
    return tuple(pathlib.Path(value).expanduser().resolve(strict=False) for value in raw)


def workspace_is_excluded(
    config: Dict[str, Any],
    value: Any,
    *,
    roots: Optional[Tuple[pathlib.Path, ...]] = None,
) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    if roots is None:
        roots = excluded_roots(config)
    if not roots:
        return False
    candidate = pathlib.Path(value).expanduser().resolve(strict=False)
    for root in roots:
        prefix = pathlib.Path(*candidate.parts[:len(root.parts)])
        if prefix == root:
            return True
        # Path equality is case-sensitive on macOS, even on case-insensitive APFS.
        with contextlib.suppress(OSError):
            if prefix.samefile(root):
                return True
    return False


def make_workspace_checker(config: Dict[str, Any]):
    """Return a per-operation memoized workspace exclusion predicate."""
    roots = excluded_roots(config)
    if not roots:
        return lambda value: False
    cache: Dict[str, bool] = {}

    def check(value: Any) -> bool:
        if not isinstance(value, str) or not value.strip():
            return False
        hit = cache.get(value)
        if hit is not None:
            return hit
        result = workspace_is_excluded(config, value, roots=roots)
        cache[value] = result
        return result

    return check


def workspace_values(event: Dict[str, Any]) -> Iterator[str]:
    containers = [event]
    disclosure = event.get("environmentDisclosure")
    if isinstance(disclosure, dict):
        containers.append(disclosure)
    payload = event.get("payload")
    if isinstance(payload, dict):
        containers.append(payload)
        for key in ("thread_settings", "record", "payload"):
            nested = payload.get(key)
            if isinstance(nested, dict):
                containers.append(nested)
                metadata = nested.get("session_metadata")
                if isinstance(metadata, dict):
                    containers.append(metadata)
    for container in containers:
        for key in ("cwd", "project", "workspace_root", "workspace"):
            value = container.get(key)
            if isinstance(value, str):
                decoded = antigravity.uri_to_path(value)
                if decoded:
                    yield decoded
        for key in ("workspace_roots", "workspaces", "workspaceUris", "workspace_uris"):
            values = container.get(key)
            if isinstance(values, list):
                for value in values:
                    decoded = antigravity.uri_to_path(value)
                    if decoded:
                        yield decoded


def _kimi_workspace(path: pathlib.Path) -> Any:
    if path.name != "wire.jsonl" or path.parent.parent.name != "agents":
        return None
    state = path.parent.parent.parent / "state.json"
    try:
        with state.open("rb") as handle:
            value = json.load(handle)
        return value.get("cwd") if isinstance(value, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def scan_transcript_workspaces(
    path: pathlib.Path,
    *,
    start_offset: int = 0,
    existing: Iterable[str] = (),
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[Tuple[str, ...], int, bool]:
    """Scan structured workspace fields from start_offset through EOF.

    Returns (distinct_workspaces, safe_offset, excluded_hit). When config is
    provided, stops immediately on the first workspace matching excluded_roots
    (so private transcripts do not pay to scan to EOF). safe_offset only
    advances past complete newline-terminated lines so an in-progress trailing
    line is re-checked on the next incremental pass.
    """
    workspaces: Dict[str, None] = {}
    checked: Set[str] = set()
    for value in existing:
        if value not in workspaces:
            workspaces[value] = None
            if config is not None and value not in checked:
                checked.add(value)
                if workspace_is_excluded(config, value):
                    return tuple(workspaces), start_offset, True
    safe_offset = start_offset
    with open_transcript(path) as handle:
        if start_offset:
            handle.seek(start_offset)
        while True:
            line_start = handle.tell()
            raw = handle.readline()
            if not raw:
                break
            complete_line = raw.endswith(b"\n")
            if complete_line:
                safe_offset = handle.tell()
            else:
                safe_offset = line_start
            # An escaped JSON key needs decoding too. Never match a path in prose.
            if not _line_may_have_workspace(raw):
                continue
            with contextlib.suppress(UnicodeDecodeError, json.JSONDecodeError):
                event = json.loads(raw)
                if isinstance(event, dict):
                    for value in workspace_values(event):
                        if value not in workspaces:
                            workspaces[value] = None
                            if config is not None and value not in checked:
                                checked.add(value)
                                if workspace_is_excluded(config, value):
                                    return tuple(workspaces), safe_offset, True
    return tuple(workspaces), safe_offset, False


@functools.lru_cache(maxsize=16384)
def _recorded_workspaces(path: pathlib.Path, identity: Tuple[int, ...]) -> Tuple[str, ...]:
    """Cache only workspace fields. Appends and atomic replacements change the key."""
    workspaces, _, _ = scan_transcript_workspaces(path)
    return workspaces


_PUBLIC_SCAN_CACHE: Dict[Tuple[pathlib.Path, Tuple[int, ...]], Tuple[str, ...]] = {}
_PUBLIC_SCAN_CACHE_MAX = 16384


def transcript_is_excluded(
    config: Dict[str, Any],
    path: pathlib.Path,
    *,
    antigravity_workspaces: Optional[Sequence[str]] = None,
) -> bool:
    """Check structured workspace fields through the final JSONL record."""
    if not config.get("excluded_workspaces"):
        return False
    kimi_workspace = _kimi_workspace(path)
    if kimi_workspace is not None and workspace_is_excluded(config, kimi_workspace):
        return True
    if antigravity_workspaces is not None:
        for workspace in antigravity_workspaces:
            if workspace_is_excluded(config, workspace):
                return True
    elif antigravity.is_transcript_path(path, allow_compact=True):
        for workspace in antigravity.lookup_workspaces_for_transcript(path):
            if workspace_is_excluded(config, workspace):
                return True
    try:
        info = path.stat()
        identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        cache_key = (path, identity)
        cached = _PUBLIC_SCAN_CACHE.get(cache_key)
        if cached is not None:
            return any(workspace_is_excluded(config, value) for value in cached)
        workspaces, _, excluded_hit = scan_transcript_workspaces(path, config=config)
        if excluded_hit:
            return True
        if len(_PUBLIC_SCAN_CACHE) >= _PUBLIC_SCAN_CACHE_MAX:
            _PUBLIC_SCAN_CACHE.clear()
        _PUBLIC_SCAN_CACHE[cache_key] = workspaces
        return False
    except FileNotFoundError:
        # Retained public catalog evidence can outlive its live transcript.
        return False
    except OSError:
        return True


def remember_workspaces(conn: Any, rows: Iterable[Tuple[str, str, int, int, int, str, str]]) -> None:
    """Record the workspaces of public transcripts, so checking one again reads only what was added."""
    conn.executemany(
        """
        INSERT INTO transcript_workspaces(
            harness,relpath,size_bytes,mtime_ns,byte_offset,prefix_sha256,workspaces_json
        ) VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(harness,relpath) DO UPDATE SET
            size_bytes=excluded.size_bytes,mtime_ns=excluded.mtime_ns,
            byte_offset=excluded.byte_offset,prefix_sha256=excluded.prefix_sha256,
            workspaces_json=excluded.workspaces_json
        """,
        rows,
    )


def transcript_is_excluded_cached(
    config: Dict[str, Any],
    conn: Any,
    harness: Optional[str],
    relpath: Optional[str],
    path: pathlib.Path,
    *,
    antigravity_workspaces: Optional[Sequence[str]] = None,
) -> bool:
    """Fast live-consistent privacy check using catalog.transcript_workspaces + stat/tail-scan."""
    if not config.get("excluded_workspaces"):
        return False
    kimi_workspace = _kimi_workspace(path)
    if kimi_workspace is not None and workspace_is_excluded(config, kimi_workspace):
        return True
    if harness == "antigravity" or antigravity.is_transcript_path(path, allow_compact=True):
        if antigravity_workspaces is None:
            antigravity_workspaces = antigravity.lookup_workspaces_for_transcript(path)
        for workspace in antigravity_workspaces:
            if workspace_is_excluded(config, workspace):
                return True
    if conn is not None and harness and relpath:
        row = None
        with contextlib.suppress(Exception):
            row = conn.execute(
                "SELECT size_bytes,mtime_ns,byte_offset,prefix_sha256,workspaces_json "
                "FROM transcript_workspaces WHERE harness=? AND relpath=?",
                (harness, relpath),
            ).fetchone()
        if row is not None:
            try:
                info = transcript_stat(path)
            except FileNotFoundError:
                return False
            except OSError:
                return True
            try:
                cached_ws = tuple(json.loads(row[4]))
            except Exception:
                cached_ws = ()
            c_size, c_mtime, c_offset, c_prefix = int(row[0]), int(row[1]), int(row[2]), str(row[3])
            if info.st_size == c_size and info.st_mtime_ns == c_mtime:
                return any(workspace_is_excluded(config, w) for w in cached_ws)
            if info.st_size >= c_offset and c_offset > 0:
                import hashlib
                digest = hashlib.sha256()
                try:
                    with open_transcript(path) as handle:
                        digest.update(handle.read(65536))
                except FileNotFoundError:
                    return False
                except OSError:
                    return True
                if digest.hexdigest() == c_prefix:
                    try:
                        _, _, excluded_hit = scan_transcript_workspaces(
                            path, start_offset=c_offset, existing=cached_ws, config=config,
                        )
                        return excluded_hit
                    except FileNotFoundError:
                        return False
                    except OSError:
                        return True
    return transcript_is_excluded(config, path, antigravity_workspaces=antigravity_workspaces)
