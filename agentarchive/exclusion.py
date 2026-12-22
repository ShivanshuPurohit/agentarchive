"""Takes excluded workspaces out of a staged capture: their sessions, and what those left in shared files.

A transcript names its workspace. Around it, apps keep rows in databases, entries in prompt histories and
state files, and files named after a session. All of that goes with the session it belongs to.
"""

from __future__ import annotations

import collections
import concurrent.futures
import contextlib
import functools
import json
import os
import pathlib
import re
import sqlite3
from typing import Any, Callable, Counter, Dict, Iterable, Iterator, List, NamedTuple, Optional, Set, Tuple

from privacy_filter import (
    _kimi_workspace,
    excluded_roots,
    make_workspace_checker,
    remember_workspaces,
    scan_transcript_workspaces,
    transcript_is_excluded,
    workspace_is_excluded,
)

from . import antigravity, common as utils, indexing, storage

Names = Set[Tuple[str, str]]  # (harness, path) of each file a capture leaves out.
WorkspaceRow = Tuple[int, int, int, str, str]
WorkspaceCache = Dict[Tuple[str, str], Tuple[int, int, int, str, Tuple[str, ...]]]
# How many folders down a session has one of its own, which holds everything else it wrote.
SESSION_FOLDERS = {"antigravity": 3, "kimi": 3, "muse": 5}
# These are judged by the transcripts in them.
TRANSCRIPT_FOLDERS = {"projects", "sessions", "archived_sessions", "brain", "sqlite_consistent"}
CLAUDE_SESSION_FOLDERS = ("file-history", "image-cache", "tasks")  # Copies of edited files, pictures, to-do lists.
SESSION_COLUMN = re.compile(r"id|parent_id|(?!last_|winning_)(\w+_)?(thread|session|conversation)_(stream_|parent_)?id")
WORKSPACE_COLUMN = re.compile(r"cwds?|path|workspace_(root|uris?|path)")
OWN_COLUMNS = ("thread_id", "session_id", "conversation_id", "id", "project_id")
ATTACHMENT = re.compile(r"/attachments/([0-9a-f-]{36})")
PLAN_NAME = re.compile(rb'"slug":"([\w-]+)"')
ROOTED = re.compile(r"(?:/|~/|file:)[^\0\n]*")
# `cwds = [...]` in a Codex automation, `cwd: ...` in a memory it wrote about one thread.
FIELD = re.compile(r"(?m)^\s*(?:cwds?|thread_id|target_thread_id)\s*[=:]\s*(?:\[[^\]]*\]|.*$)")
# Rewriting a database clears its unused space too. A bigger one only drops its free pages, so a scrap can
# survive in a half-used one: rewritten, restic would have to store all of it again in every snapshot.
REWRITE_BELOW = 64 << 20


class Sessions(NamedTuple):
    private: Set[str]  # Session IDs.
    kept: Dict[pathlib.Path, Tuple[str, str]]  # Every other transcript, with its harness and session ID.
    counts: Counter[str]


def _entries(folder: pathlib.Path) -> List[pathlib.Path]:
    return sorted(folder.iterdir()) if folder.is_dir() else []


def _drop(data: pathlib.Path, gone: Names, path: pathlib.Path) -> None:
    """Delete a staged file or folder and note the names its files have in the inventory and the index."""
    files = [path] if path.is_symlink() or not path.is_dir() else [
        pathlib.Path(folder, name) for folder, _, names in os.walk(path) for name in names
    ]
    for file in files:
        harness, _, relative = file.relative_to(data).as_posix().partition("/")
        gone.update({(harness, relative), (harness, utils.transcript_relpath(relative))})
    storage.remove_entry(str(path))


# Sessions: every transcript recorded in an excluded workspace, with all that lies beside it.

def _workspace_cache(conn: Optional[sqlite3.Connection]) -> WorkspaceCache:
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            "SELECT harness,relpath,size_bytes,mtime_ns,byte_offset,prefix_sha256,workspaces_json "
            "FROM transcript_workspaces"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    cache = {}
    for harness, relpath, size, mtime, offset, prefix, workspaces in rows:
        with contextlib.suppress(ValueError, TypeError):
            cache[str(harness), str(relpath)] = (int(size), int(mtime), int(offset), str(prefix), tuple(json.loads(workspaces)))
    return cache


def _evaluate(
    config: Dict[str, Any],
    ag_meta: Dict[str, Dict[str, Dict[str, Any]]],
    cache: WorkspaceCache,
    item: Tuple[str, pathlib.Path, str],
) -> Tuple[bool, Optional[WorkspaceRow]]:
    """Whether a transcript is excluded, and else what to remember about it. Safe to run in threads."""
    harness, path, relative = item
    kimi_ws = _kimi_workspace(path)
    if kimi_ws is not None and workspace_is_excluded(config, kimi_ws):
        return True, None
    ag_workspaces: Optional[List[str]] = None
    if harness == "antigravity":
        coords = antigravity.transcript_coordinates(path, allow_compact=True)
        if coords is not None:
            _, surface, cid = coords
            entry = ag_meta.get(surface, {}).get(cid)
            ag_workspaces = list(entry.get("workspaces") or []) if entry else []
            if any(workspace_is_excluded(config, workspace) for workspace in ag_workspaces):
                return True, None
    if relative.startswith("claude/"):  # A checkpoint from the hook: read once, so not worth remembering.
        return transcript_is_excluded(config, path, antigravity_workspaces=ag_workspaces), None
    try:
        info = utils.transcript_stat(path)
        start, known, prefix = 0, (), None
        cached = cache.get((harness, relative))
        if cached is not None:
            if (info.st_size, info.st_mtime_ns) == cached[:2]:
                return any(workspace_is_excluded(config, value) for value in cached[4]), None
            if info.st_size >= cached[2] > 0:
                prefix = indexing.prefix_sha256(path)
                if prefix == cached[3]:
                    start, known = cached[2], cached[4]
        workspaces, safe_offset, excluded = scan_transcript_workspaces(
            path, start_offset=start, existing=known, config=config,
        )
        if excluded:
            return True, None
        prefix = prefix or indexing.prefix_sha256(path)
    except FileNotFoundError:
        return False, None
    except OSError:
        return True, None
    return False, (
        info.st_size, info.st_mtime_ns, safe_offset, prefix, json.dumps(list(workspaces), ensure_ascii=False),
    )


def _session_id(harness: str, relative: str) -> Optional[str]:
    """The session a transcript belongs to, which is the parent's if a subagent wrote it."""
    if harness == "codex":
        found = utils.UUID_RE.findall(relative)[-1:]
    else:  # The name of a Claude project folder can hold the ID of another session.
        found = utils.UUID_RE.findall(relative.split("/", 2)[-1] if relative.startswith("projects/") else relative)[:1]
    return found[0].lower() if found else None


def _drop_session(data: pathlib.Path, gone: Names, harness: str, path: pathlib.Path, owner: Optional[str]) -> None:
    """Delete a transcript with the folder that holds the rest of its session."""
    if data / "hook_inbox" in path.parents:
        _drop(data, gone, path.parent)
        return
    parts = path.relative_to(data / harness).parts
    _drop(data, gone, data.joinpath(harness, *parts[:SESSION_FOLDERS.get(harness, len(parts))]))
    companions = path.with_name(path.name.split(".jsonl", 1)[0])
    if owner and companions.is_dir() and not companions.is_symlink():
        _drop(data, gone, companions)


def _private_claude_folders(config: Dict[str, Any], projects: pathlib.Path) -> Iterator[pathlib.Path]:
    """The project folders of excluded workspaces.

    Claude names the folder after the workspace path, and the notes and state
    inside it record no workspace of their own. The name is ambiguous
    (`/work/private/a` and `/work/private-a` share one), so a folder stays when
    a transcript in it was recorded in a public workspace of exactly that name.
    """
    def folder_name(path: Any) -> str:
        return re.sub(r"[^A-Za-z0-9]", "-", str(path))

    private = {folder_name(root) for root in excluded_roots(config)}
    private |= {folder_name(pathlib.Path(value).expanduser()) for value in config.get("excluded_workspaces", ())}
    for folder in _entries(projects):
        if not any(folder.name == name or folder.name.startswith(name + "-") for name in private):
            continue
        recorded = (
            workspace
            for path in folder.rglob("*.jsonl*") if path.is_file()
            for workspace in scan_transcript_workspaces(path)[0]
        )
        if not any(folder_name(value) == folder.name and not workspace_is_excluded(config, value) for value in recorded):
            yield folder


def _remove_empty_workspace_folders(data: pathlib.Path) -> None:
    """These harnesses name a folder after its workspace, which tells even with no session left in it."""
    for root in (data / "pi" / "sessions", data / "kimi" / "sessions"):
        for folder in _entries(root):
            if folder.is_dir() and not folder.is_symlink() and not any(files for _, _, files in os.walk(folder)):
                storage.remove_entry(str(folder))


def remove_sessions(
    config: Dict[str, Any], stage: pathlib.Path, gone: Names, conn: Optional[sqlite3.Connection] = None,
) -> Sessions:
    """Delete every session of an excluded workspace from a stage. `conn` remembers the workspaces of the others."""
    data, counts = stage / "data", collections.Counter()
    ag_root = data / "antigravity"
    ag_meta = {surface: antigravity.load_surface_metadata(ag_root, surface) for surface in antigravity.SURFACES}
    is_private = make_workspace_checker(config)
    cache = _workspace_cache(conn)
    learned: Dict[Tuple[str, str], WorkspaceRow] = {}
    transcripts = list(indexing.indexable_jsonl(stage))
    private_paths: Set[pathlib.Path] = set()
    scans: List[Tuple[str, pathlib.Path, str]] = []
    for harness, path, relative in transcripts:
        # An unchanged file that was checked before costs one stat. The others are read in threads.
        cached = cache.get((harness, relative))
        if cached is not None and harness != "antigravity" and path.name != "wire.jsonl":
            try:
                info = path.stat()
            except FileNotFoundError:
                continue
            except OSError:
                private_paths.add(path)
                continue
            if utils.transcript_unchanged(path, info, cached[0], cached[1]):
                if any(map(is_private, cached[4])):
                    private_paths.add(path)
                continue
        scans.append((harness, path, relative))
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for (harness, path, relative), (hit, row) in zip(
            scans, pool.map(functools.partial(_evaluate, config, ag_meta, cache), scans),
        ):
            if hit:
                private_paths.add(path)
            elif row is not None:
                learned[harness, relative] = row
    # Originals, hook checkpoints and child transcripts can omit the workspace
    # recorded by another copy of the same session.
    owners = {path: _session_id(harness, relative) for harness, path, relative in transcripts}
    private = {owners[path] for path in private_paths} - {None}
    private |= antigravity.private_conversations(ag_meta, private, is_private)
    kept: Dict[pathlib.Path, Tuple[str, str]] = {}
    forgotten: List[Tuple[str, str]] = []
    plans = _entries(data / "claude" / "plans")
    for harness, path, relative in transcripts:
        owner = owners[path]
        if path not in private_paths and owner not in private:
            if owner:
                kept[path] = (harness, owner)
            continue
        # The name of an excluded file must not even remain in the workspace cache.
        learned.pop((harness, relative), None)
        forgotten.append((harness, relative))
        gone.add((harness, relative))
        if path.exists():  # Else it went with the folder of its session.
            if plans and harness == "claude":  # A plan is named by the random words its session goes by.
                private.update(name.decode() for name in PLAN_NAME.findall(path.read_bytes()))
            _drop_session(data, gone, harness, path, owner)
            counts[harness] += 1
    for path in list(antigravity.conversation_files(ag_root, private)):
        if path.exists():
            _drop(data, gone, path)
    for folder in list(_private_claude_folders(config, data / "claude" / "projects")):
        _drop(data, gone, folder)
        counts["claude project folders"] += 1
    _remove_empty_workspace_folders(data)
    if conn is not None and (learned or forgotten):
        with contextlib.suppress(sqlite3.OperationalError):
            conn.executemany("DELETE FROM transcript_workspaces WHERE harness=? AND relpath=?", forgotten)
            remember_workspaces(conn, [(*key, *row) for key, row in learned.items()])
            conn.commit()
    return Sessions(private, kept, counts)


# Traces: entries of those sessions in files that hold the entries of all sessions.

class Private:
    """Tells whether a short text names an excluded session or lies in an excluded workspace."""

    def __init__(self, config: Dict[str, Any], ids: Set[str]) -> None:
        self.ids = ids
        self.excluded = make_workspace_checker(config)
        roots = {str(root) for root in excluded_roots(config)}
        roots |= {os.path.expanduser(value) for value in config.get("excluded_workspaces", ())}
        self.root = re.compile("(?:" + "|".join(sorted(map(re.escape, roots))) + r")(?![\w.-])")

    def named_in(self, text: str) -> bool:
        return any(found.lower() in self.ids for found in utils.UUID_RE.findall(text))

    def mentioned_in(self, text: str) -> bool:
        return self.named_in(text) or self.root.search(text) is not None

    def path(self, text: Any) -> bool:
        return isinstance(text, str) and text[:1] in ("/", "~", "f") and len(text) <= 4096 \
            and ROOTED.fullmatch(text) is not None \
            and (self.named_in(text) or self.excluded(antigravity.uri_to_path(text)))

    def __call__(self, text: Any) -> bool:
        # A sentence may mention a session and still be public.
        return self.path(text) or isinstance(text, str) and 36 <= len(text) <= 4096 and " " not in text and self.named_in(text)

    def workspace(self, value: Any) -> bool:
        """The same for a workspace field: one path or address, or a list of them."""
        return any(map(self.path, antigravity.uris_to_paths(value)))

    def place(self, item: Dict[str, Any]) -> bool:
        """Whether something lies in an excluded workspace, by one of its fields or by all its folders."""
        return any(self.path(value) or isinstance(value, list) and value and all(map(self.path, value)) for value in item.values())

    def entry(self, item: Any) -> bool:
        """Whether an entry is about something private, by one of its own fields."""
        return self.place(item) or any(map(self, item.values())) if isinstance(item, dict) else self(item)

    def section(self, text: str) -> bool:
        """The same for a section of a text file, by its heading and its fields."""
        return any(map(self.mentioned_in, [text.split("\n", 1)[0], *FIELD.findall(text)]))


def _objects(path: pathlib.Path) -> Iterator[Dict[str, Any]]:
    for raw in path.read_bytes().splitlines() if path.is_file() else ():
        with contextlib.suppress(ValueError):
            value = json.loads(raw)
            if isinstance(value, dict):
                yield value


def _public_lines(raw: bytes, private: Private) -> bytes:
    kept: List[bytes] = []
    held: List[bytes] = []
    for line in raw.splitlines(keepends=True):
        try:
            item = json.loads(line)
        except ValueError:  # Cut off. Without an end it is still being written, and whole in the next capture.
            if line.endswith(b"\n") and not private.mentioned_in(line.decode("utf-8", "replace")):
                kept.append(line)
            continue
        held.append(line)
        if isinstance(item, str):
            continue  # Muse writes a prompt on one line, and where it was typed on the next.
        if not private.entry(item):
            kept += held
        held = []
    return b"".join(kept + held)


def _public_json(raw: bytes, private: Private) -> bytes:
    def public(value: Any) -> Any:
        if isinstance(value, list):
            return [public(item) for item in value if not private.entry(item)]
        if not isinstance(value, dict):
            return value
        kept = {}
        for key, item in value.items():
            if private(key) or private(item):
                continue
            named = utils.UUID_RE.findall(key) if isinstance(item, dict) else ()
            if named and private.entry(item):
                if private.place(item):  # A project, say. What points to it goes too.
                    private.ids.update(name.lower() for name in named)
                continue
            kept[key] = public(item)
        return kept

    try:
        value = json.loads(raw)
    except ValueError:
        if private.mentioned_in(raw.decode("utf-8", "replace")):
            raise
        return raw
    known, kept = -1, value
    while len(private.ids) != known:  # A project found late can be named further up.
        known, kept = len(private.ids), public(kept)
    if kept == value:
        return raw
    layout: Dict[str, Any] = {"indent": 2} if raw.startswith(b"{\n") else {"separators": (",", ":")}
    return json.dumps(kept, ensure_ascii=False, **layout).encode("utf-8", "surrogatepass")


def _public_sections(start: str, raw: bytes, private: Private) -> bytes:
    head, *sections = re.split(start, raw.decode("utf-8", "surrogateescape"))
    kept = [section for section in sections if not private.section(section)]
    return "".join([head, *kept]).encode("utf-8", "surrogateescape")


FILTERS: Dict[str, Callable[[bytes, Private], bytes]] = {
    ".jsonl": _public_lines,
    ".json": _public_json,
    ".toml": functools.partial(_public_sections, r"(?m)^(?=\[)"),  # `[projects."/some/folder"]`
    ".md": functools.partial(_public_sections, r"(?m)^(?=## Thread )"),  # Codex's raw memories.
}


def _mark(path: pathlib.Path, times: os.stat_result, removed: int) -> None:
    """Restic and the inventory go by size and time: a filtered copy must not pass for another version."""
    os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns + 1 + removed))


def _filter_file(path: pathlib.Path, private: Private) -> int:
    kind = next((suffix for suffix in path.suffixes if suffix in FILTERS), None)
    if kind is None or path.is_symlink() or not path.is_file():
        return 0
    raw, times = path.read_bytes(), path.stat()
    kept = FILTERS[kind](raw, private)
    if kept == raw:
        return 0
    path.write_bytes(kept)
    _mark(path, times, abs(len(raw) - len(kept)))
    return 1


def _tables(conn: sqlite3.Connection) -> List[Tuple[str, List[str], List[str], bool]]:
    """Each table with the columns that name sessions or workspaces, and whether it is a full-text index."""
    found = conn.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
    indexes = tuple(f"{name}_" for name, sql in found if "using fts" in (sql or "").lower())
    tables = []
    for name, _ in found:
        if name.startswith(indexes):  # Internal to a full-text index, and off limits.
            continue
        columns = [row[1] for row in conn.execute(f'PRAGMA table_info("{name}")')]
        sessions = [column for column in columns if SESSION_COLUMN.fullmatch(column)
                    or column == "project_id" and name.startswith("project")]
        workspaces = [column for column in columns if WORKSPACE_COLUMN.fullmatch(column)]
        if sessions or workspaces:
            tables.append((name, sessions, workspaces, f"{name}_" in indexes))
    return tables


def _load_ids(conn: sqlite3.Connection, ids: Iterable[str]) -> None:
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS private(id TEXT PRIMARY KEY)")
    conn.executemany("INSERT OR IGNORE INTO temp.private VALUES(?)", [(form,) for name in ids for form in (name, name.upper())])


def _learn(path: pathlib.Path, private: Private) -> int:
    """Add the sessions that a database places in an excluded workspace, their children and their attachments."""
    ids = private.ids
    with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        tables = _tables(conn)
        for table, sessions, workspaces, _ in tables:
            own = next((column for column in OWN_COLUMNS if column in sessions), None)
            if not own or not workspaces:
                continue
            places: Dict[str, List[bool]] = collections.defaultdict(list)
            for name, *folders in conn.execute(f'''SELECT "{own}","{'","'.join(workspaces)}" FROM "{table}"'''):
                if isinstance(name, str):
                    places[name.lower()].append(any(map(private.workspace, folders)))
            # A project is private when all its folders are. A session has only one.
            ids.update(name for name, rows in places.items() if utils.UUID_RE.fullmatch(name) and all(rows))
        known = -1
        while len(ids) != known:
            known = len(ids)
            _load_ids(conn, ids)
            for table, sessions, _, _ in tables:
                parent = next((column for column in sessions if "parent" in column), None)
                child = next((column for column in ("child_thread_id", *OWN_COLUMNS) if column in sessions), None)
                if parent and child:
                    ids.update(str(row[0]).lower() for row in conn.execute(
                        f'SELECT "{child}" FROM "{table}" WHERE "{parent}" IN (SELECT id FROM temp.private)'))
        for table, sessions, _, _ in tables:
            for column in sessions:
                for row in conn.execute(f'SELECT * FROM "{table}" WHERE "{column}" IN (SELECT id FROM temp.private)'):
                    ids.update(name for value in row if isinstance(value, str) for name in ATTACHMENT.findall(value))
    return 0


def _filter_database(path: pathlib.Path, private: Private) -> int:
    """Delete the rows of private sessions, and the unused space where their text would survive."""
    times = path.stat()
    with contextlib.closing(sqlite3.connect(str(path), timeout=60, isolation_level=None)) as conn:
        for pragma in ("secure_delete=ON", "synchronous=OFF", "journal_mode=MEMORY"):
            conn.execute(f"PRAGMA {pragma}")
        _load_ids(conn, private.ids)
        conn.execute("BEGIN")
        start = conn.total_changes
        for table, sessions, workspaces, is_index in _tables(conn):
            before = conn.total_changes
            for column in sessions:
                conn.execute(f'DELETE FROM "{table}" WHERE "{column}" IN (SELECT id FROM temp.private)')
            for column in workspaces:
                values = conn.execute(f'SELECT DISTINCT "{column}" FROM "{table}"').fetchall()
                conn.executemany(f'DELETE FROM "{table}" WHERE "{column}"=?', [row for row in values if private.workspace(row[0])])
            if is_index and conn.total_changes > before:  # Until merged, its segments still hold the deleted words.
                conn.execute(f'''INSERT INTO "{table}"("{table}") VALUES('optimize')''')
        removed = conn.total_changes - start
        conn.execute("COMMIT")
        rewritten = times.st_size < REWRITE_BELOW
        if rewritten:
            conn.execute("VACUUM")
        elif removed or conn.execute("PRAGMA freelist_count").fetchone()[0]:
            conn.execute("PRAGMA incremental_vacuum").fetchall()
            rewritten = True
    storage.clear_sqlite_temp_sidecars(path)
    if rewritten:
        _mark(path, times, removed)
    return removed


def _belongings(data: pathlib.Path, sessions: Sessions, private: Private, conn: Any) -> Iterator[pathlib.Path]:
    """Files and folders of private sessions that lie away from their transcripts."""
    claude, codex = data / "claude", data / "codex"
    public = {owner for harness, owner in sessions.kept.values() if harness == "claude"}
    if conn is not None:
        public |= {str(row[0]).lower() for row in conn.execute("SELECT session_id FROM sessions WHERE harness='claude'")}
    public -= private.ids

    def copies(folder: pathlib.Path) -> Set[str]:  # Each is named by a hash of the edited file's path, and a version.
        return {copy.name.split("@")[0] for copy in _entries(folder)}

    edited = set().union(*(copies(claude / "file-history" / owner) for owner in public))
    for path in (path for folder in CLAUDE_SESSION_FOLDERS for path in _entries(claude / folder)):
        owner = path.name.lower()
        # Claude deletes old transcripts first, and then nothing says where a session ran. It stays if it only
        # edited files that public sessions edited too.
        if utils.UUID_RE.fullmatch(owner) and owner not in public and (owner in private.ids or copies(path) - edited):
            yield path
    pasted = {
        paste.get("contentHash") for entry in _objects(claude / "history.jsonl")
        if isinstance(entry.get("pastedContents"), dict)
        for paste in entry["pastedContents"].values() if isinstance(paste, dict)
    }
    yield from (path for path in _entries(claude / "paste-cache") if path.stem not in pasted)
    yield from (path for path in _entries(claude / "plans") if re.split(r"\.|-agent-", path.name)[0] in private.ids)
    yield from (path.parent for path in claude.glob("jobs/*/state.json") if any(map(private.entry, _objects(path))))
    for path in (*codex.glob("automations/*/automation.toml"), *codex.glob("memories/rollout_summaries/*.md")):
        if private.section(path.read_text(encoding="utf-8", errors="replace")):
            yield path.parent if path.name == "automation.toml" else path
    yield from (path for path in claude.glob("projects/*/*") if private.named_in(path.name))
    for top in data.glob("*/*"):
        if top.name in TRANSCRIPT_FOLDERS or top.name in CLAUDE_SESSION_FOLDERS or not top.is_dir():
            continue
        for folder, folders, names in os.walk(top):
            folders[:] = [name for name in folders if name not in TRANSCRIPT_FOLDERS]
            yield from (pathlib.Path(folder, name) for name in (*folders, *names) if private.named_in(name))


def remove_traces(
    config: Dict[str, Any], stage: pathlib.Path, sessions: Sessions, gone: Names, conn: Optional[sqlite3.Connection] = None,
) -> List[str]:
    """Delete what excluded sessions left in shared files. Return a warning for each file left out unchecked."""
    data, counts, warnings = stage / "data", sessions.counts, []
    private = Private(config, sessions.private)

    def attempt(action: Callable[[pathlib.Path, Private], int], path: pathlib.Path) -> int:
        if not path.exists():
            return 0
        try:
            return action(path, private)
        except (OSError, ValueError, sqlite3.Error) as exc:
            _drop(data, gone, path)
            warnings.append(f"left out {path.name}, which could not be checked for excluded workspaces: {exc}")
            return 0

    for entry in _objects(data / "claude" / "history.jsonl"):
        if private.workspace(entry.get("project")):
            private.ids.update(name.lower() for name in utils.UUID_RE.findall(str(entry.get("sessionId"))))
    databases = [path for path in sorted(data.glob("*/sqlite_consistent/**/*")) if path.is_file()]
    for path in databases:
        attempt(_learn, path)
    for path in (*data.glob("*/*"), *data.glob("antigravity/*/*"), *data.glob("codex/memories/*")):
        if path.parent.name != "agentarchive":  # Its own configuration names the excluded workspaces.
            counts["shared files"] += attempt(_filter_file, path)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        rows = pool.map(functools.partial(attempt, _filter_database), databases)
        for path, (harness, owner) in sessions.kept.items():
            if owner in private.ids and path.exists():  # Only a database told that it ran there, or its parent did.
                _drop_session(data, gone, harness, path, owner)
                counts[harness] += 1
        for path in list(_belongings(data, sessions, private, conn)):
            if path.exists():
                _drop(data, gone, path)
                counts["other files and folders"] += 1
        counts["database rows"] += sum(rows)
    return warnings
