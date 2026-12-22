"""Google Antigravity (app and CLI `agy`) layout, metadata, and privacy helpers."""

from __future__ import annotations

import contextlib
import json
import pathlib
import re
import sqlite3
import time
import urllib.parse
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple

SURFACES = ("antigravity", "antigravity-cli")
UUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_METADATA_BLOCK_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>",
    re.S,
)
_USER_REQUEST_TAG_RE = re.compile(r"</?USER_REQUEST>")
_SYSTEM_PREFIX_RE = re.compile(
    r"^\s*The following is a <SYSTEM_MESSAGE>.*?<SYSTEM_MESSAGE>\s*",
    re.S,
)
_SYSTEM_CLOSE_RE = re.compile(r"\s*</SYSTEM_MESSAGE>\s*$")
_SENDER_RE = re.compile(r"\bsender=([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\b", re.I)
_TITLE_PBTXT_RE = re.compile(r'(?:^|\s)title:\s*"((?:\\.|[^"\\])*)"')
_MAX_METADATA_BYTES = 512 * 1024


def uri_to_path(uri: Any) -> Optional[str]:
    """Convert a `file://` URI or local path string to a filesystem path."""
    if not isinstance(uri, str) or not uri.strip():
        return None
    text = uri.strip()
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme == "file":
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            path = f"//{parsed.netloc}{urllib.parse.unquote(parsed.path)}"
        else:
            path = urllib.parse.unquote(parsed.path)
        if len(path) >= 3 and path[0] == "/" and path[2] == ":" and path[1].isalpha():
            path = path[1:]
        return path or None
    if not parsed.scheme:
        return text
    return None


def uris_to_paths(value: Any) -> List[str]:
    """Decode a JSON array string or list of workspace URIs into local paths."""
    raw = value
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            try:
                raw = json.loads(stripped)
            except ValueError:
                raw = [stripped]
        else:
            raw = [stripped]
    if not isinstance(raw, list):
        return []
    found: List[str] = []
    for item in raw:
        decoded = uri_to_path(item)
        if decoded and decoded not in found:
            found.append(decoded)
    return found


def is_transcript_path(path: pathlib.Path, *, allow_compact: bool = False) -> bool:
    """Return True for `.../<surface>/brain/<id>/.system_generated/logs/transcript_full.jsonl`."""
    names = {"transcript_full.jsonl", "transcript.jsonl"} if allow_compact else {"transcript_full.jsonl"}
    if path.name not in names:
        return False
    parents = path.parents
    if len(parents) < 5:
        return False
    return (
        parents[0].name == "logs"
        and parents[1].name == ".system_generated"
        and parents[3].name == "brain"
    )


def transcript_coordinates(
    path: pathlib.Path, *, allow_compact: bool = False
) -> Optional[Tuple[pathlib.Path, str, str]]:
    """Return `(harness_root, surface_name, conversation_id)` for an Antigravity log."""
    if not is_transcript_path(path, allow_compact=allow_compact):
        return None
    parents = path.parents
    conversation_id = parents[2].name.lower()
    surface_dir = parents[4]
    harness_root = parents[5] if len(parents) > 5 else surface_dir.parent
    return harness_root, surface_dir.name, conversation_id


def clean_user_text(content: str) -> str:
    """Strip Antigravity system-injected metadata tags while keeping user prose."""
    raw = str(content or "")
    cleaned = _METADATA_BLOCK_RE.sub("", raw)
    cleaned = _USER_REQUEST_TAG_RE.sub("", cleaned).strip()
    return cleaned or raw.strip()


def clean_system_text(content: str) -> Tuple[str, Optional[str]]:
    """Unwrap `<SYSTEM_MESSAGE>` boilerplate and return `(text, sender_uuid)`."""
    raw = str(content or "")
    sender_match = _SENDER_RE.search(raw)
    sender = sender_match.group(1).lower() if sender_match else None
    cleaned = _SYSTEM_PREFIX_RE.sub("", raw)
    cleaned = _SYSTEM_CLOSE_RE.sub("", cleaned).strip()
    return cleaned or raw.strip(), sender


def parse_annotation_title(path: pathlib.Path) -> Optional[str]:
    """Read `title:"..."` from an Antigravity `annotations/<id>.pbtxt` file."""
    try:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_METADATA_BYTES + 1)
        if not raw or len(raw) > _MAX_METADATA_BYTES:
            return None
        text = raw.decode("utf-8", errors="replace")
    except OSError:
        return None
    match = _TITLE_PBTXT_RE.search(text)
    if not match:
        return None
    encoded = match.group(1)
    try:
        decoded = json.loads(f'"{encoded}"')
    except ValueError:
        decoded = encoded.replace('\\"', '"').replace("\\\\", "\\")
    return decoded.strip() or None


def _open_readonly_sqlite(db_path: pathlib.Path) -> Optional[sqlite3.Connection]:
    if not db_path.is_file():
        return None
    for attempt in range(3):
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return conn
        except sqlite3.Error as exc:
            if conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    conn.close()
            message = str(exc).lower()
            if "locked" not in message and "busy" not in message:
                break
            if attempt < 2:
                time.sleep(0.02 * (attempt + 1))
    if not pathlib.Path(str(db_path) + "-wal").exists() and not pathlib.Path(str(db_path) + "-journal").exists():
        with contextlib.suppress(sqlite3.Error):
            conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            return conn
    return None


def _summary_db_candidates(harness_root: pathlib.Path, surface: str) -> List[pathlib.Path]:
    surfaces = [surface] + [other for other in SURFACES if other != surface]
    candidates: List[pathlib.Path] = []
    for name in surfaces:
        for candidate in (
            harness_root / "sqlite_consistent" / name / "conversation_summaries.db",
            harness_root / name / "conversation_summaries.db",
        ):
            if candidate.is_file() and candidate not in candidates:
                candidates.append(candidate)
    return candidates


def _merge_workspaces(entry: Dict[str, Any], paths: Sequence[str]) -> None:
    existing: List[str] = entry.setdefault("workspaces", [])
    for item in paths:
        if item and item not in existing:
            existing.append(item)
    if existing and not entry.get("cwd"):
        entry["cwd"] = existing[0]


def _read_summaries_db(db_path: pathlib.Path, out: Dict[str, Dict[str, Any]]) -> None:
    conn = _open_readonly_sqlite(db_path)
    if conn is None:
        return
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(conversation_summaries)")}
        if "conversation_id" not in cols:
            return
        wanted = [
            col for col in (
                "conversation_id", "title", "workspace_uris", "parent_conversation_id",
                "agent_name", "nesting_depth", "last_modified_time", "app_data_dir",
            )
            if col in cols
        ]
        for row in conn.execute(f"SELECT {','.join(wanted)} FROM conversation_summaries"):
            cid = str(row["conversation_id"] or "").strip().lower()
            if not cid:
                continue
            entry = out.setdefault(cid, {"conversation_id": cid, "workspaces": []})
            if "workspace_uris" in cols:
                _merge_workspaces(entry, uris_to_paths(row["workspace_uris"]))
            if "parent_conversation_id" in cols:
                parent = str(row["parent_conversation_id"] or "").strip().lower()
                if parent and not entry.get("parent_id"):
                    entry["parent_id"] = parent
            if "title" in cols:
                title = str(row["title"] or "").strip()
                if title and not entry.get("title"):
                    entry["title"] = title
            if "agent_name" in cols:
                agent = str(row["agent_name"] or "").strip()
                if agent and not entry.get("agent_name"):
                    entry["agent_name"] = agent
            if "last_modified_time" in cols:
                updated = str(row["last_modified_time"] or "").strip()
                if updated and not updated.startswith("0001-01-01") and not entry.get("updated"):
                    entry["updated"] = updated
    except sqlite3.Error:
        return
    finally:
        conn.close()


def _read_subagent_descriptors(surface_dir: pathlib.Path, out: Dict[str, Dict[str, Any]]) -> None:
    brain = surface_dir / "brain"
    if not brain.is_dir():
        return
    for descriptor in sorted(brain.glob("*/.system_generated/subagents/*.json")):
        if not descriptor.is_file():
            continue
        parent_id = descriptor.parents[2].name.lower()
        try:
            with descriptor.open("rb") as handle:
                raw = handle.read(_MAX_METADATA_BYTES + 1)
            if len(raw) > _MAX_METADATA_BYTES:
                continue
            obj = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(obj, dict):
            continue
        cid = str(obj.get("conversationId") or descriptor.stem).strip().lower()
        if not cid:
            continue
        entry = out.setdefault(cid, {"conversation_id": cid, "workspaces": []})
        if parent_id and parent_id != cid and not entry.get("parent_id"):
            entry["parent_id"] = parent_id
        _merge_workspaces(entry, uris_to_paths(obj.get("workspaceUris")))
        desc = obj.get("subagentDescriptor")
        if isinstance(desc, dict):
            if desc.get("typeName") and not entry.get("agent_name"):
                entry["agent_name"] = str(desc["typeName"])
            if desc.get("role") and not entry.get("role"):
                entry["role"] = str(desc["role"])


def _read_history_workspaces(surface_dir: pathlib.Path, out: Dict[str, Dict[str, Any]]) -> None:
    history = surface_dir / "history.jsonl"
    if not history.is_file():
        return
    try:
        with history.open("rb") as handle:
            for raw in handle:
                if len(raw) > _MAX_METADATA_BYTES:
                    continue
                with contextlib.suppress(UnicodeDecodeError, json.JSONDecodeError):
                    obj = json.loads(raw)
                    if not isinstance(obj, dict):
                        continue
                    cid = str(obj.get("conversationId") or "").strip().lower()
                    workspace = uri_to_path(obj.get("workspace"))
                    if cid and workspace:
                        entry = out.setdefault(cid, {"conversation_id": cid, "workspaces": []})
                        _merge_workspaces(entry, [workspace])
    except OSError:
        return


def _read_annotations(surface_dir: pathlib.Path, out: Dict[str, Dict[str, Any]]) -> None:
    annotations = surface_dir / "annotations"
    if not annotations.is_dir():
        return
    for pbtxt in sorted(annotations.glob("*.pbtxt")):
        if not pbtxt.is_file():
            continue
        title = parse_annotation_title(pbtxt)
        if not title:
            continue
        cid = pbtxt.stem.lower()
        entry = out.setdefault(cid, {"conversation_id": cid, "workspaces": []})
        entry["title"] = title


def _resolve_lineage(entries: Dict[str, Dict[str, Any]], surface: str) -> None:
    for cid, entry in entries.items():
        entry.setdefault("surface", surface)
        cur = cid
        seen: Set[str] = {cur}
        root = cid
        while True:
            parent = str(entries.get(cur, {}).get("parent_id") or "").strip().lower()
            if not parent or parent in seen:
                break
            seen.add(parent)
            root = parent
            parent_entry = entries.get(parent)
            if parent_entry:
                _merge_workspaces(entry, parent_entry.get("workspaces") or [])
            cur = parent
        if entry.get("parent_id"):
            entry["root_id"] = root


def load_surface_metadata(harness_root: pathlib.Path, surface: str) -> Dict[str, Dict[str, Any]]:
    """Load merged per-conversation metadata for one Antigravity surface."""
    entries: Dict[str, Dict[str, Any]] = {}
    for db_path in _summary_db_candidates(harness_root, surface):
        _read_summaries_db(db_path, entries)
    surface_dir = harness_root / surface
    _read_subagent_descriptors(surface_dir, entries)
    _read_history_workspaces(surface_dir, entries)
    _read_annotations(surface_dir, entries)
    _resolve_lineage(entries, surface)
    return entries


def conversation_metadata(path: pathlib.Path) -> Dict[str, Any]:
    """Return metadata for the Antigravity conversation owning `path`."""
    coords = transcript_coordinates(path, allow_compact=True)
    if coords is None:
        return {}
    harness_root, surface, cid = coords
    entries = load_surface_metadata(harness_root, surface)
    entry = dict(entries.get(cid) or {"conversation_id": cid, "workspaces": [], "surface": surface})
    entry.setdefault("conversation_id", cid)
    entry.setdefault("surface", surface)
    return entry


def lookup_workspaces_for_transcript(path: pathlib.Path) -> List[str]:
    """Fast, bounded workspace lookup for `privacy_filter.transcript_is_excluded`."""
    coords = transcript_coordinates(path, allow_compact=True)
    if coords is None:
        return []
    harness_root, surface, cid = coords
    workspaces: List[str] = []
    seen_cids: Set[str] = set()
    queue: List[str] = [cid]
    surface_dir = harness_root / surface
    db_paths = _summary_db_candidates(harness_root, surface)

    while queue:
        current = queue.pop(0)
        if not current or current in seen_cids:
            continue
        seen_cids.add(current)
        for db_path in db_paths:
            conn = _open_readonly_sqlite(db_path)
            if conn is None:
                continue
            try:
                cols = {row[1] for row in conn.execute("PRAGMA table_info(conversation_summaries)")}
                if "conversation_id" not in cols:
                    continue
                select_cols = [c for c in ("workspace_uris", "parent_conversation_id") if c in cols]
                if not select_cols:
                    continue
                row = conn.execute(
                    f"SELECT {','.join(select_cols)} FROM conversation_summaries WHERE lower(conversation_id)=?",
                    (current,),
                ).fetchone()
                if row is not None:
                    if "workspace_uris" in cols:
                        for ws in uris_to_paths(row["workspace_uris"]):
                            if ws not in workspaces:
                                workspaces.append(ws)
                    if "parent_conversation_id" in cols:
                        parent = str(row["parent_conversation_id"] or "").strip().lower()
                        if parent and parent not in seen_cids:
                            queue.append(parent)
            except sqlite3.Error:
                pass
            finally:
                conn.close()
        brain = surface_dir / "brain"
        if brain.is_dir():
            for descriptor in brain.glob(f"*/.system_generated/subagents/{current}.json"):
                if not descriptor.is_file():
                    continue
                parent = descriptor.parents[2].name.lower()
                if parent and parent not in seen_cids:
                    queue.append(parent)
                try:
                    with descriptor.open("rb") as handle:
                        raw = handle.read(_MAX_METADATA_BYTES + 1)
                    if len(raw) <= _MAX_METADATA_BYTES:
                        obj = json.loads(raw)
                        if isinstance(obj, dict):
                            for ws in uris_to_paths(obj.get("workspaceUris")):
                                if ws not in workspaces:
                                    workspaces.append(ws)
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    pass
    history = surface_dir / "history.jsonl"
    if history.is_file():
        try:
            with history.open("rb") as handle:
                for raw in handle:
                    if len(raw) > _MAX_METADATA_BYTES:
                        continue
                    with contextlib.suppress(UnicodeDecodeError, json.JSONDecodeError):
                        obj = json.loads(raw)
                        if isinstance(obj, dict) and str(obj.get("conversationId") or "").strip().lower() in seen_cids:
                            ws = uri_to_path(obj.get("workspace"))
                            if ws and ws not in workspaces:
                                workspaces.append(ws)
        except OSError:
            pass
    return workspaces


def private_conversations(
    metadata: Dict[str, Dict[str, Dict[str, Any]]], known: Set[str], is_private: Callable[[str], bool],
) -> Set[str]:
    """The known private conversations, those recorded in an excluded workspace, and everything they started."""
    entries = [item for surface in metadata.values() for item in surface.items()]
    found = known | {cid for cid, entry in entries if any(map(is_private, entry.get("workspaces") or []))}
    size = -1
    while len(found) != size:
        size = len(found)
        found |= {cid for cid, entry in entries if str(entry.get("parent_id") or "").strip().lower() in found}
    return found


def conversation_files(harness_root: pathlib.Path, conversations: Set[str]) -> Iterator[pathlib.Path]:
    """The folders, titles and subagent records of these conversations, on every surface."""
    for surface in SURFACES:
        for pattern in ("brain/*", "annotations/*.pbtxt", "brain/*/.system_generated/subagents/*.json"):
            yield from (path for path in (harness_root / surface).glob(pattern) if path.stem.lower() in conversations)
