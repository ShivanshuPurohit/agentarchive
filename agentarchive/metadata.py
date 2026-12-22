"""Preservation of macOS filesystem metadata and extended attributes."""

from __future__ import annotations

import base64
import concurrent.futures
import ctypes
import errno
import hashlib
import json
import os
import pathlib
import stat
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import common as utils


_MACOS_XATTR_API: Optional[Tuple[Any, Any]] = None
_MACOS_XATTR_LOCK = threading.Lock()
_XATTR_TLS = threading.local()
_XATTR_DEFAULT_BUF = 4096
_XATTR_ENTRY_CACHE: Dict[Tuple[str, bytes], Dict[str, Any]] = {}
StageEntry = Tuple[str, str, str, os.stat_result]


def _xattr_buffers() -> Tuple[Any, Any]:
    bufs = getattr(_XATTR_TLS, "bufs", None)
    if bufs is None:
        bufs = (
            ctypes.create_string_buffer(_XATTR_DEFAULT_BUF),
            ctypes.create_string_buffer(_XATTR_DEFAULT_BUF),
        )
        _XATTR_TLS.bufs = bufs
    return bufs


def native_macos_xattrs(path: Any) -> Dict[str, bytes]:
    global _MACOS_XATTR_API
    if not utils.MACOS:
        raise NotImplementedError("native xattr fallback is macOS-only")
    if _MACOS_XATTR_API is None:
        with _MACOS_XATTR_LOCK:
            if _MACOS_XATTR_API is None:
                library = ctypes.CDLL(None, use_errno=True)
                list_xattr = library.listxattr
                list_xattr.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                    ctypes.c_int,
                ]
                list_xattr.restype = ctypes.c_ssize_t
                get_xattr = library.getxattr
                get_xattr.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_char_p,
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                    ctypes.c_uint32,
                    ctypes.c_int,
                ]
                get_xattr.restype = ctypes.c_ssize_t
                _MACOS_XATTR_API = (list_xattr, get_xattr)
    list_xattr, get_xattr = _MACOS_XATTR_API
    encoded_path = os.fsencode(path)
    no_follow = 0x0001
    name_buf, val_buf = _xattr_buffers()

    def checked(value: int, operation: str) -> int:
        if value >= 0:
            return value
        error = ctypes.get_errno()
        raise OSError(error, f"{operation}: {os.strerror(error)}", str(path))

    written = list_xattr(encoded_path, name_buf, _XATTR_DEFAULT_BUF, no_follow)
    if written < 0:
        err = ctypes.get_errno()
        if err != errno.ERANGE:
            raise OSError(err, f"listxattr: {os.strerror(err)}", str(path))
        name_bytes = checked(list_xattr(encoded_path, None, 0, no_follow), "listxattr")
        if name_bytes == 0:
            return {}
        big_names = ctypes.create_string_buffer(name_bytes)
        written = checked(list_xattr(encoded_path, big_names, name_bytes, no_follow), "listxattr")
        raw_names = big_names.raw[:written]
    elif written == 0:
        return {}
    else:
        raw_names = name_buf.raw[:written]

    result: Dict[str, bytes] = {}
    for encoded_name in raw_names.split(b"\0"):
        if not encoded_name:
            continue
        value_written = get_xattr(encoded_path, encoded_name, val_buf, _XATTR_DEFAULT_BUF, 0, no_follow)
        if value_written < 0:
            err = ctypes.get_errno()
            if err != errno.ERANGE:
                raise OSError(err, f"getxattr: {os.strerror(err)}", str(path))
            value_bytes = checked(
                get_xattr(encoded_path, encoded_name, None, 0, 0, no_follow),
                "getxattr",
            )
            if value_bytes:
                big_val = ctypes.create_string_buffer(value_bytes)
                value_written = checked(
                    get_xattr(encoded_path, encoded_name, big_val, value_bytes, 0, no_follow),
                    "getxattr",
                )
                value = big_val.raw[:value_written]
            else:
                value = b""
        elif value_written == 0:
            value = b""
        else:
            value = val_buf.raw[:value_written]
        result[encoded_name.decode("utf-8", errors="surrogateescape")] = value
    return result


def path_xattrs(path: Any) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    try:
        if hasattr(os, "listxattr") and hasattr(os, "getxattr"):
            values = {
                name: os.getxattr(path, name, follow_symlinks=False)
                for name in sorted(os.listxattr(path, follow_symlinks=False))
            }
        else:
            values = native_macos_xattrs(path)
    except (AttributeError, NotImplementedError) as exc:
        return [], str(exc)
    except OSError as exc:
        return [], repr(exc)
    result: List[Dict[str, Any]] = []
    for name, value in sorted(values.items()):
        cache_key = (name, value)
        entry = _XATTR_ENTRY_CACHE.get(cache_key)
        if entry is None:
            entry = {
                "name": name,
                "sha256": hashlib.sha256(value).hexdigest(),
                "size_bytes": len(value),
                "value_base64": base64.b64encode(value).decode("ascii"),
            }
            if len(_XATTR_ENTRY_CACHE) < 4096:
                _XATTR_ENTRY_CACHE[cache_key] = entry
        result.append(entry)
    return result, None


def _walk_harness_subtree(harness: str, dir_path: str, top_info: os.stat_result) -> List[StageEntry]:
    entries: List[StageEntry] = [(harness, ".", dir_path, top_info)]
    if not stat.S_ISDIR(top_info.st_mode):
        return entries

    def _walk_dir(path: str, rel_prefix: str) -> None:
        with os.scandir(path) as it:
            children = sorted(it, key=lambda item: item.name)
        for child in children:
            rel = f"{rel_prefix}/{child.name}" if rel_prefix else child.name
            info = child.stat(follow_symlinks=False)
            entries.append((harness, rel, child.path, info))
            if stat.S_ISDIR(info.st_mode):
                _walk_dir(child.path, rel)

    _walk_dir(dir_path, "")
    return entries


def walk_stage_data(stage: pathlib.Path) -> List[StageEntry]:
    """Single-pass os.scandir walk of stage/data in exact Path.rglob sorted order."""
    data = stage / "data"
    if not data.is_dir():
        raise RuntimeError(f"staging tree has no data directory: {stage}")
    with os.scandir(str(data)) as top_it:
        top_children = sorted(top_it, key=lambda item: item.name)
    top_items = [
        (child.name, child.path, child.stat(follow_symlinks=False))
        for child in top_children
    ]
    if len(top_items) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(top_items))) as pool:
            chunks = list(pool.map(lambda item: _walk_harness_subtree(*item), top_items))
        entries: List[StageEntry] = []
        for chunk in chunks:
            entries.extend(chunk)
        return entries
    if len(top_items) == 1:
        return _walk_harness_subtree(*top_items[0])
    return []


def _build_metadata_line(entry: StageEntry) -> Tuple[str, Optional[str]]:
    harness, relpath, full_path, info = entry
    mode = info.st_mode
    if stat.S_ISREG(mode):
        file_type = "file"
    elif stat.S_ISDIR(mode):
        file_type = "directory"
    elif stat.S_ISLNK(mode):
        file_type = "symlink"
    else:
        file_type = "other"
    birthtime = getattr(info, "st_birthtime", None)
    xattrs, xattr_error = path_xattrs(full_path)
    warning: Optional[str] = None
    if xattr_error:
        row: Dict[str, Any] = {
            "birthtime_ns": int(birthtime * 1_000_000_000) if birthtime is not None else None,
            "file_type": file_type,
            "flags": getattr(info, "st_flags", None),
            "harness": harness,
            "inode": info.st_ino,
            "nlink": info.st_nlink,
            "relpath": relpath,
            "xattr_error": xattr_error,
            "xattrs": xattrs,
        }
        warning = f"xattr inventory failed for {full_path}: {xattr_error}"
    else:
        row = {
            "birthtime_ns": int(birthtime * 1_000_000_000) if birthtime is not None else None,
            "file_type": file_type,
            "flags": getattr(info, "st_flags", None),
            "harness": harness,
            "inode": info.st_ino,
            "nlink": info.st_nlink,
            "relpath": relpath,
            "xattrs": xattrs,
        }
    line = json.dumps(row, ensure_ascii=True, separators=(",", ":"))
    return line, warning


def _build_metadata_chunk(chunk: Sequence[StageEntry]) -> Tuple[str, int, List[str]]:
    out: List[str] = []
    warnings: List[str] = []
    for entry in chunk:
        line, warning = _build_metadata_line(entry)
        out.append(line)
        if warning:
            warnings.append(warning)
    return ("\n".join(out) + "\n") if out else "", len(out), warnings


def write_platform_metadata(
    stage: pathlib.Path,
    *,
    entries: Optional[Sequence[StageEntry]] = None,
) -> Tuple[pathlib.Path, str, int, List[str]]:
    if entries is None:
        entries = walk_stage_data(stage)
    text_parts: List[str] = []
    warnings: List[str] = []
    count = 0
    # Past four processes the kernel's attribute calls stop getting faster.
    step = max(1, -(-len(entries) // 4))
    chunks = [entries[start:start + step] for start in range(0, len(entries), step)]
    for part_text, part_count, part_warnings in utils.parallel(_build_metadata_chunk, chunks, 1000 * len(entries)):
        text_parts.append(part_text)
        count += part_count
        warnings.extend(part_warnings)
    encoded = "".join(text_parts).encode("utf-8")
    destination = stage / "meta" / "platform-metadata.jsonl"
    utils.atomic_write(destination, encoded, 0o600)
    return destination, hashlib.sha256(encoded).hexdigest(), count, warnings
