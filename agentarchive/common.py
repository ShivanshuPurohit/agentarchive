"""Shared constants, bounded formatting, hashing, and filesystem primitives."""

from __future__ import annotations

import collections
import contextlib
import ctypes
import datetime as dt
import functools
import hashlib
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import uuid
from typing import Any, BinaryIO, Callable, Dict, Iterator, NamedTuple, Optional, Sequence


VERSION = "1.7.0"
LABEL_CAPTURE = "org.agentarchive.capture"
LABEL_VERIFY = "org.agentarchive.verify"
KEYCHAIN_SERVICE = "org.agentarchive.restic-local"
KEYCHAIN_ACCOUNT = "agentarchive"
HOME = pathlib.Path.home()
MACOS = sys.platform == "darwin"
DEFAULT_STATE = HOME / ("Library/Application Support" if MACOS else ".local/share") / "AgentArchive"
DEFAULT_CONFIG = DEFAULT_STATE / "config.json"
DEFAULT_SOURCE_ROOT = pathlib.Path(__file__).resolve().parent.parent
UUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
URL_RE = re.compile(r"https?://[^\s<>\]\[()\"']+")
GITHUB_PR_RE = re.compile(r"https?://github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)", re.I)
GITHUB_ISSUE_RE = re.compile(r"https?://github\.com/([^/\s]+)/([^/\s]+)/issues/(\d+)", re.I)
SUCCESSFUL_CAPTURE_STATUSES = ("complete", "local_complete_offsite_failed")
DURABLE_CAPTURE_STATUSES = SUCCESSFUL_CAPTURE_STATUSES + (
    "recovered_orphan",
    "orphan_recovery_pending_cleanup",
)
# A transcript, the original Claude Desktop keeps beside one it rewrote on import,
# and a rollout Codex compressed in place once it went cold.
TRANSCRIPT_SUFFIXES = (".jsonl", ".jsonl.pre-import", ".jsonl.zst")
COORDINATE_FORMS = (
    "i:{claude,codex,pi,muse,kimi,antigravity}:BLOCK_ID, r:codex:PAYLOAD_ID, l:{claude,codex}:BLOCK_ID, "
    "s:DOCUMENT_ID, or /absolute/raw/path.jsonl:LINE"
)


def source_variant(relpath: str) -> str:
    """Name a transcript file's variant: `canonical`, or `pre-import` for the kept original."""
    return "pre-import" if relpath.endswith(".jsonl.pre-import") else "canonical"


def transcript_relpath(relpath: str) -> str:
    """Keep one coordinate for a rollout before and after Codex compresses it."""
    return relpath[:-4] if relpath.endswith(".jsonl.zst") else relpath


class _Buffer(ctypes.Structure):
    _fields_ = [("data", ctypes.c_void_p), ("size", ctypes.c_size_t), ("pos", ctypes.c_size_t)]


@functools.lru_cache(maxsize=1)
def _zstd() -> Any:
    for name in ("/opt/homebrew/lib/libzstd.dylib", "/usr/local/lib/libzstd.dylib", "libzstd.so.1"):
        with contextlib.suppress(OSError):
            library = ctypes.CDLL(name)
            break
    else:
        raise RuntimeError("libzstd is required to read compressed Codex sessions; install zstd with brew or apt")
    size, data = ctypes.c_size_t, ctypes.c_char_p
    library.ZSTD_getFrameContentSize.argtypes, library.ZSTD_getFrameContentSize.restype = [data, size], ctypes.c_uint64
    library.ZSTD_decompress.argtypes, library.ZSTD_decompress.restype = [data, size, data, size], size
    library.ZSTD_isError.argtypes = [size]
    library.ZSTD_getErrorName.argtypes, library.ZSTD_getErrorName.restype = [size], data
    library.ZSTD_createDStream.restype, library.ZSTD_freeDStream.argtypes = ctypes.c_void_p, [ctypes.c_void_p]
    library.ZSTD_decompressStream.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Buffer), ctypes.POINTER(_Buffer)]
    library.ZSTD_decompressStream.restype = size
    return library


_ZSTD_SIZE_LIMIT = 1 << 34  # zstd reports a size it does not know, or a broken frame, as a huge number.


def open_transcript(path: pathlib.Path) -> BinaryIO:
    """Open a transcript's text for seeking reads, unpacking a compressed rollout in memory."""
    if path.suffix != ".zst":
        return path.open("rb")
    library, packed = _zstd(), path.read_bytes()
    size = library.ZSTD_getFrameContentSize(packed, len(packed))
    allocate = ctypes.pythonapi.PyBytes_FromStringAndSize
    allocate.argtypes, allocate.restype = [ctypes.c_void_p, ctypes.c_ssize_t], ctypes.py_object
    while True:
        # Unpacked straight into the bytes that BytesIO then reads: a rollout can be hundreds of megabytes.
        text = allocate(None, max(2, size if size < _ZSTD_SIZE_LIMIT else 16 * len(packed)))
        written = library.ZSTD_decompress(text, len(text), packed, len(packed))
        if not library.ZSTD_isError(written):
            return io.BytesIO(text if written == len(text) else text[:written])
        reason = library.ZSTD_getErrorName(written).decode()
        size = 4 * len(text)
        if "too small" not in reason or size >= _ZSTD_SIZE_LIMIT:
            raise OSError(f"cannot decompress {path}: {reason}")


def open_transcript_head(path: pathlib.Path, size: int = 512 * 1024) -> BinaryIO:
    """Open a transcript to peek at its start, unpacking no more than that of a compressed one."""
    if path.suffix != ".zst":
        return path.open("rb")
    library, text = _zstd(), ctypes.create_string_buffer(size)
    with path.open("rb") as handle:
        packed = handle.read(size)
    source = _Buffer(ctypes.cast(packed, ctypes.c_void_p), len(packed), 0)
    target = _Buffer(ctypes.addressof(text), size, 0)
    stream = library.ZSTD_createDStream()
    try:
        while source.pos < source.size and target.pos < target.size:
            if library.ZSTD_isError(library.ZSTD_decompressStream(stream, target, source)):
                raise OSError(f"cannot decompress {path}")
    finally:
        library.ZSTD_freeDStream(stream)
    return io.BytesIO(memoryview(text)[:target.pos])


class TranscriptStat(NamedTuple):
    st_size: int
    st_mtime_ns: int


def transcript_unchanged(path: pathlib.Path, info: Any, size: int, mtime_ns: int) -> bool:
    """Whether a transcript is the one already read, compressed since then or not.

    Codex copies the mtime onto the file it compresses, so for those the mtime
    alone decides and thousands of cold rollouts need no read at all.
    """
    return info.st_mtime_ns == mtime_ns and (path.suffix == ".zst" or info.st_size == size)


def transcript_stat(path: pathlib.Path, info: Any = None) -> Any:
    """Size and mtime of a transcript's text, which its zstd frame header records."""
    info = path.stat() if info is None else info
    if path.suffix != ".zst":
        return info
    with path.open("rb") as handle:
        frame = handle.read(18)
    size = _zstd().ZSTD_getFrameContentSize(frame, len(frame))
    if size >= _ZSTD_SIZE_LIMIT:
        with open_transcript(path) as handle:
            size = handle.seek(0, os.SEEK_END)
    return TranscriptStat(size, info.st_mtime_ns)


@functools.lru_cache(maxsize=1)
def _workers() -> Any:
    import concurrent.futures
    import multiprocessing
    # Reading large transcripts leaves a worker holding about a quarter of a gigabyte.
    memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    count = max(1, min(os.cpu_count() or 1, memory >> 29))
    return concurrent.futures.ProcessPoolExecutor(count, mp_context=multiprocessing.get_context("spawn"))


def parallel(function: Callable[[Any], Any], items: Sequence[Any], work_bytes: int) -> Iterator[Any]:
    """Yield function(item) in order, on every core once there is enough work to repay starting them."""
    if work_bytes < 32_000_000 or len(items) < 2:
        yield from map(function, items)
        return
    pending: Any = collections.deque()
    for item in items:
        pending.append(_workers().submit(function, item))
        if len(pending) >= 4 * (os.cpu_count() or 1):  # Bounds how many results wait in memory.
            yield pending.popleft().result()
    while pending:
        yield pending.popleft().result()


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def capture_id() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")


def compact(text: str, limit: int = 2000) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def progress(message: str) -> None:
    print(f"AgentArchive [{utc_now()}] {message}", file=sys.stderr, flush=True)


def md_cell(text: str, limit: int = 180) -> str:
    return compact(text or "", limit).replace("|", "&#124;")


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def atomic_write(path: pathlib.Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex}")
    with temp.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(temp, mode)
    os.replace(temp, path)


def write_json(path: pathlib.Path, value: Any, mode: int = 0o600) -> None:
    atomic_write(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), mode)


def read_json(path: pathlib.Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def ensure_private_tree(state: pathlib.Path) -> None:
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state, 0o700)
    for rel in (
        "audits",
        "audits/staging",
        "bin",
        "logs",
        "manifests",
        "metadata-supplements",
        "queue",
        "staging",
        "staging-trash",
        "indexes",
        "indexes/sessions",
    ):
        path = state / rel
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path, 0o700)


def run(
    command: Sequence[str],
    *,
    cwd: Optional[pathlib.Path] = None,
    env: Optional[Dict[str, str]] = None,
    check: bool = True,
    capture: bool = True,
    timeout: Optional[int] = None,
) -> subprocess.CompletedProcess:
    result = subprocess.run(
        list(command),
        cwd=str(cwd) if cwd else None,
        env=env,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        timeout=timeout,
    )
    if check and result.returncode != 0:
        stderr = compact(result.stderr or "", 4000)
        stdout = compact(result.stdout or "", 2000)
        raise RuntimeError(f"command failed ({result.returncode}): {' '.join(command)}\n{stderr or stdout}")
    return result
