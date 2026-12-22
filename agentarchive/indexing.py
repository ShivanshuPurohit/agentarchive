"""Transcript extraction and incremental indexing with source provenance."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import operator
import os
import pathlib
import re
import sqlite3
import stat
from privacy_filter import make_workspace_checker, remember_workspaces, workspace_is_excluded, workspace_values
from transcript_model import TRANSCRIPT_SUFFIXES, source_variant
from transcript_usage import UsageIndex
from typing import Any, Dict, Iterable, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple

from . import antigravity, common as utils, reports
from .common import GITHUB_ISSUE_RE, GITHUB_PR_RE, UUID_RE


TOOL_CALLS_VERSION = 1
# Bump to read every indexed transcript again for model-call receipts (the usage table).
USAGE_VERSION = 1
CODEX_TOOL_TYPES = {
    "function_call", "custom_tool_call", "function_call_output", "custom_tool_call_output",
}


def parse_timestamp(value: Any) -> Optional[dt.datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except Exception:
        return None


def after_cutoff(timestamp: Any, cutoff: str) -> bool:
    value = parse_timestamp(timestamp)
    boundary = parse_timestamp(cutoff)
    return bool(value and boundary and value > boundary)


def path_session_id(harness: str, relative: str, obj: Dict[str, Any]) -> str:
    for key in ("sessionId", "session_id", "sessionID"):
        value = obj.get(key)
        if isinstance(value, str) and UUID_RE.fullmatch(value):
            return value.lower()
    payload = obj.get("payload")
    if harness == "codex" and isinstance(payload, dict):
        value = payload.get("id")
        if isinstance(value, str) and UUID_RE.fullmatch(value):
            return value.lower()
    matches = UUID_RE.findall(relative)
    if harness == "kimi":
        parts = pathlib.PurePosixPath(relative).parts
        root = matches[-1].lower() if matches else parts[1] if len(parts) > 1 else pathlib.Path(relative).stem
        agent = obj.get("agentId")
        if not isinstance(agent, str) and len(parts) >= 2:
            agent = parts[-2]
        return root if agent == "main" else f"{root}--{agent or 'unknown'}"
    if harness == "antigravity":
        parts = pathlib.PurePosixPath(relative).parts
        if len(parts) >= 3 and parts[1] == "brain":
            return parts[2].lower()
        if matches:
            return matches[0].lower()
    if harness == "claude" and matches:
        return matches[0].lower()
    if matches:
        return matches[-1].lower()
    return pathlib.Path(relative).stem


_BASE64_DATA_RE = re.compile(r"^(?:data:image/[^;]+;base64,)?[A-Za-z0-9+/=\r\n]{1024,}$")
_BASE64_PREFIXES = ("iVBORw0KGgo", "/9j/4AAQ", "R0lGODlh", "R0lGODdh", "UklGR", "data:image/")


def _is_base64_media_string(value: Any) -> bool:
    if not isinstance(value, str) or len(value) < 1024:
        return False
    head = value[:64]
    if any(head.startswith(prefix) for prefix in _BASE64_PREFIXES):
        return True
    return len(value) >= 4096 and _BASE64_DATA_RE.match(value[:4096]) is not None and " " not in value[:1024]


def _strip_base64_media(value: Any) -> Any:
    """Drop unsearchable base64 image payloads while preserving any sibling text."""
    if isinstance(value, str):
        return None if _is_base64_media_string(value) else value
    if isinstance(value, list):
        cleaned = [_strip_base64_media(item) for item in value]
        cleaned = [item for item in cleaned if item is not None]
        return cleaned or None
    if isinstance(value, dict):
        kind = str(value.get("type") or value.get("kind") or "")
        if kind in {"image", "input_image"}:
            return None
        source = value.get("source")
        if isinstance(source, dict) and source.get("type") == "base64":
            return None
        out: Dict[str, Any] = {}
        for k, v in value.items():
            if k in {"base64", "data", "image_url"} and _is_base64_media_string(v):
                continue
            cleaned_v = _strip_base64_media(v)
            if cleaned_v is not None:
                out[k] = cleaned_v
        return out or None
    return value


def _extract_tool_result_strings(value: Any) -> List[str]:
    """Collect meaningful text fields from a Claude toolUseResult object."""
    found: List[str] = []
    if isinstance(value, str):
        if value.strip() and not _is_base64_media_string(value):
            found.append(value)
    elif isinstance(value, list):
        for item in value:
            found.extend(_extract_tool_result_strings(item))
    elif isinstance(value, dict):
        for key in ("stdout", "stderr", "error", "content", "text", "output", "message"):
            if key in value:
                found.extend(_extract_tool_result_strings(value[key]))
        if isinstance(value.get("file"), dict):
            found.extend(_extract_tool_result_strings(value["file"].get("content")))
    return found


def text_from_content(value: Any) -> List[Tuple[str, Optional[str], str]]:
    """Return (kind, tool_name, text) without silently dropping unknown text."""
    found: List[Tuple[str, Optional[str], str]] = []
    if value is None:
        return found
    if isinstance(value, str):
        if value.strip() and not _is_base64_media_string(value):
            found.append(("text", None, value))
        return found
    if isinstance(value, list):
        for item in value:
            found.extend(text_from_content(item))
        return found
    if not isinstance(value, dict):
        return found
    kind = str(value.get("type") or value.get("kind") or "object")
    if kind in {"image", "input_image"}:
        return found
    source = value.get("source")
    if isinstance(source, dict) and source.get("type") == "base64":
        return found
    tool_name = value.get("name") if isinstance(value.get("name"), str) else None
    emitted = False
    for key in ("text", "thinking", "summary", "output_text", "input_text", "message"):
        text = value.get(key)
        if isinstance(text, str) and text.strip() and not _is_base64_media_string(text):
            found.append((kind, tool_name, text))
            emitted = True
    for key in ("content", "output", "result", "toolUseResult", "tool_result"):
        nested = value.get(key)
        if nested is not None:
            for nested_kind, nested_name, text in text_from_content(nested):
                found.append((kind if kind != "object" else nested_kind, tool_name or nested_name, text))
                emitted = True
    arguments = value.get("arguments")
    if arguments is None and kind in {"tool_use", "function_call", "custom_tool_call"}:
        arguments = value.get("input")
    if arguments is not None:
        if isinstance(arguments, str):
            text = "" if _is_base64_media_string(arguments) else arguments
        else:
            cleaned_args = _strip_base64_media(arguments)
            text = json.dumps(cleaned_args, ensure_ascii=False, sort_keys=True) if cleaned_args is not None else ""
        if text.strip():
            found.append(("tool_call", tool_name, text))
            emitted = True
    if not emitted and kind in {"tool_result", "function_call_output", "custom_tool_call_output"}:
        cleaned = _strip_base64_media(value)
        if cleaned is not None:
            # Skip empty wrapper dicts left after stripping only base64 media payloads.
            inner = cleaned.get("result") if isinstance(cleaned, dict) and set(cleaned.keys()) <= {"type", "result"} else cleaned
            if inner is not None and inner != {} and inner != []:
                text = json.dumps(cleaned, ensure_ascii=False, sort_keys=True)
                found.append((kind, tool_name, text))
    return found


def _micros_timestamp(value: Any) -> Optional[str]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    try:
        return dt.datetime.fromtimestamp(
            value / 1_000_000, dt.timezone.utc
        ).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def _millis_timestamp(value: Any) -> Optional[str]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    try:
        return dt.datetime.fromtimestamp(
            value / 1_000, dt.timezone.utc
        ).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def extract_event(
    harness: str,
    relative: str,
    obj: Dict[str, Any],
) -> Tuple[str, Optional[str], Optional[str], Optional[str], List[Tuple[str, Optional[str], str, Optional[str]]], Dict[str, Any]]:
    timestamp = obj.get("timestamp")
    session_id = path_session_id(harness, relative, obj)
    parent_id = None
    cwd = None
    model = None
    blocks: List[Tuple[str, Optional[str], str, Optional[str]]] = []
    metadata: Dict[str, Any] = {}
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
    message = obj.get("message") if isinstance(obj.get("message"), dict) else None

    if harness == "codex":
        # Older rollouts store tool records directly; newer ones wrap a payload.
        if not payload and obj.get("type") in CODEX_TOOL_TYPES:
            payload = obj
        if payload:
            timestamp = timestamp or payload.get("timestamp")
            parent_id = payload.get("parent_thread_id") or payload.get("forked_from_id")
            cwd = payload.get("cwd")
            model = payload.get("model") or payload.get("model_provider")
            metadata["root_id"] = payload.get("session_id")
            role = payload.get("role") if isinstance(payload.get("role"), str) else None
            item_type = str(payload.get("type") or obj.get("type") or "event")
            for kind, name, text in text_from_content(payload.get("content")):
                blocks.append((kind if kind != "text" else item_type, name, text, role))
            for key in ("arguments", "output", "message", "summary", "replacement_history"):
                if key in payload:
                    for kind, name, text in text_from_content({"type": item_type, key: payload[key], "name": payload.get("name")}):
                        blocks.append((kind, name or payload.get("name"), text, role))
            # Freeform/code-mode calls use input, not arguments. Append rather
            # than reorder existing blocks so prior source coordinates stay valid.
            if item_type in {"function_call", "custom_tool_call"} and payload.get("arguments") is None:
                for kind, name, text in text_from_content(
                    {"type": item_type, "input": payload.get("input"), "name": payload.get("name")}
                ):
                    blocks.append((kind, name, text, role))
        return session_id, parent_id, cwd, model, blocks, {"timestamp": timestamp, **metadata}

    if harness == "kimi":
        timestamp = _millis_timestamp(obj.get("time") or obj.get("created_at")) or timestamp
        root = UUID_RE.findall(relative)
        root_id = root[-1].lower() if root else session_id.split("--", 1)[0]
        if session_id != root_id:
            parent_id = root_id
            metadata["root_id"] = root_id
        disclosure = obj.get("environmentDisclosure")
        if isinstance(disclosure, dict) and isinstance(disclosure.get("cwd"), str):
            cwd = disclosure["cwd"]
        model = obj.get("modelAlias") or obj.get("model")
        top = obj.get("type")
        origin = obj.get("origin") if isinstance(obj.get("origin"), dict) else {}
        if top in {"turn.prompt", "turn.steer"} and origin.get("kind") == "user":
            for kind, name, text in text_from_content(obj.get("input")):
                blocks.append((kind, name, text, "user"))
        elif top == "context.append_loop_event":
            event = obj.get("event") if isinstance(obj.get("event"), dict) else {}
            event_type = event.get("type")
            if event_type == "content.part":
                part = event.get("part") if isinstance(event.get("part"), dict) else {}
                if part.get("type") == "think" and isinstance(part.get("think"), str):
                    blocks.append(("thinking", None, part["think"], "reasoning"))
                elif part.get("type") == "text" and isinstance(part.get("text"), str):
                    blocks.append(("text", None, part["text"], "assistant"))
            elif event_type == "tool.call":
                args = event.get("args")
                text = args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False, sort_keys=True)
                name = event.get("name") if isinstance(event.get("name"), str) else None
                blocks.append(("tool_call", name, text, "assistant"))
            elif event_type == "tool.result":
                result = event.get("result") if isinstance(event.get("result"), dict) else {}
                value = result.get("output") if "output" in result else result
                for kind, name, text in text_from_content({"type": "tool_result", "content": value}):
                    blocks.append((kind, name, text, "tool"))
        elif top == "context.append_message" and message:
            role = message.get("role") if isinstance(message.get("role"), str) else None
            if role in {"assistant", "tool"}:
                for kind, name, text in text_from_content(message.get("content")):
                    blocks.append(("tool_result" if role == "tool" else kind, name, text, role))
            if role == "assistant":
                for call in message.get("toolCalls") or []:
                    if not isinstance(call, dict):
                        continue
                    function = call.get("function") if isinstance(call.get("function"), dict) else {}
                    args = function.get("arguments")
                    text = args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False, sort_keys=True)
                    name = function.get("name") if isinstance(function.get("name"), str) else None
                    blocks.append(("tool_call", name, text, "assistant"))
        return session_id, parent_id, cwd, model, blocks, {"timestamp": timestamp, **metadata}

    if harness == "muse":
        # One JSONL envelope per runtime event; only committed conversation
        # records become blocks. Task lifecycle, reminder, refill, retained
        # frame, and model-configuration records stay raw-only.
        timestamp = _micros_timestamp(obj.get("recorded_at")) or timestamp
        stream = obj.get("stream") if isinstance(obj.get("stream"), dict) else {}
        if isinstance(stream.get("id"), str) and UUID_RE.fullmatch(stream["id"]):
            session_id = stream["id"].lower()
        matches = UUID_RE.findall(relative)
        if matches and matches[0].lower() != session_id:
            parent_id = matches[0].lower()
            metadata["root_id"] = parent_id
        record = payload.get("record") if isinstance(payload.get("record"), dict) else {}
        intake = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
        intake_meta = (
            intake.get("session_metadata")
            if isinstance(intake.get("session_metadata"), dict) else {}
        )
        cwd = (record.get("workspace_root") or record.get("cwd")
               or intake_meta.get("workspace_root") or intake_meta.get("cwd"))
        if not isinstance(cwd, str):
            cwd = None
        model = record.get("model_id") if isinstance(record.get("model_id"), str) else None
        event = payload.get("event") if isinstance(payload.get("event"), dict) else {}
        kind = event.get("kind")
        if payload.get("kind") == "run":
            if kind == "started" and isinstance(event.get("prompt"), str):
                blocks.append(("text", None, event["prompt"], "user"))
            elif kind == "inbox_item_queued":
                source = event.get("source") if isinstance(event.get("source"), dict) else {}
                if source.get("source") == "user_steer":
                    inner = (event.get("payload")
                             if isinstance(event.get("payload"), dict) else {})
                    text = inner.get("prompt") or event.get("body")
                    if isinstance(text, str):
                        blocks.append(("text", None, text, "user"))
            elif kind == "assistant_message_committed" and isinstance(event.get("text"), str):
                blocks.append(("text", None, event["text"], "assistant"))
            elif kind == "assistant_tool_calls_committed":
                for call in event.get("tool_calls") or []:
                    if not isinstance(call, dict):
                        continue
                    args = call.get("args")
                    if isinstance(args, str):
                        text = args
                    elif args is not None:
                        text = json.dumps(args, ensure_ascii=False, sort_keys=True)
                    else:
                        text = ""
                    if text.strip():
                        name = call.get("name") if isinstance(call.get("name"), str) else None
                        blocks.append(("tool_call", name, text, "assistant"))
            elif kind == "tool_result_batch_committed":
                for result in event.get("results") or []:
                    if isinstance(result, dict) and isinstance(result.get("text"), str):
                        blocks.append(("tool_result", None, result["text"], "tool"))
            elif kind == "reasoning_summary_committed" and isinstance(event.get("text"), str):
                blocks.append(("reasoning_summary", None, event["text"], "reasoning"))
            elif (kind == "reasoning_committed" and isinstance(event.get("text"), str)
                  and event["text"].strip()):
                blocks.append(("reasoning", None, event["text"], "reasoning"))
            elif kind == "model_completed" and isinstance(event.get("model"), str):
                model = event["model"] or model
        return session_id, parent_id, cwd, model, blocks, {"timestamp": timestamp, **metadata}

    if harness == "antigravity":
        timestamp = obj.get("created_at") or timestamp
        model = obj.get("model") if isinstance(obj.get("model"), str) and obj.get("model").strip() else None
        step_type = str(obj.get("type") or "")
        content = obj.get("content")
        thinking = obj.get("thinking")
        error = obj.get("error")
        if step_type == "USER_INPUT":
            if isinstance(content, str):
                cleaned = antigravity.clean_user_text(content)
                if cleaned:
                    blocks.append(("text", None, cleaned, "user"))
            elif content is not None:
                for kind, name, text in text_from_content(content):
                    blocks.append((kind, name, text, "user"))
        elif step_type == "PLANNER_RESPONSE":
            if isinstance(thinking, str) and thinking.strip():
                blocks.append(("thinking", None, thinking, "reasoning"))
            if isinstance(content, str) and content.strip():
                blocks.append(("text", None, content, "assistant"))
            elif content is not None:
                for kind, name, text in text_from_content(content):
                    blocks.append((kind, name, text, "assistant"))
            for call in obj.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                name = call.get("name") if isinstance(call.get("name"), str) else None
                args = call.get("args")
                if args is None:
                    args = call.get("arguments")
                if args is None:
                    args = call.get("input")
                text = args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False, sort_keys=True)
                if text.strip():
                    blocks.append(("tool_call", name, text, "assistant"))
        elif step_type == "GENERIC":
            if isinstance(content, str) and content.strip():
                blocks.append(("tool_result", None, content, "tool"))
            elif content is not None:
                for kind, name, text in text_from_content(content):
                    blocks.append(("tool_result", name, text, "tool"))
            if isinstance(error, str) and error.strip() and (
                not isinstance(content, str) or error.strip() not in content
            ):
                blocks.append(("tool_result", None, error, "tool"))
        elif step_type == "SYSTEM_MESSAGE":
            if isinstance(content, str) and content.strip():
                cleaned, sender = antigravity.clean_system_text(content)
                # Only a subagent's opening step (step_index 0) names its parent;
                # later SYSTEM_MESSAGEs on a parent carry replies from its own children.
                if sender and sender != session_id and obj.get("step_index") == 0:
                    parent_id = sender
                    metadata["root_id"] = sender
                if cleaned:
                    blocks.append(("text", None, cleaned, "system"))
            elif content is not None:
                for kind, name, text in text_from_content(content):
                    blocks.append((kind, name, text, "system"))
        else:
            if isinstance(thinking, str) and thinking.strip():
                blocks.append(("thinking", None, thinking, "reasoning"))
            if content is not None:
                src = str(obj.get("source") or "")
                role = "user" if src == "USER_EXPLICIT" else ("assistant" if src == "MODEL" else "system")
                for kind, name, text in text_from_content(content):
                    blocks.append((kind, name, text, role))
            if isinstance(error, str) and error.strip() and (
                not isinstance(content, str) or error.strip() not in content
            ):
                blocks.append(("error", None, error, "system"))
        return session_id, parent_id, cwd, model, blocks, {"timestamp": timestamp, **metadata}

    if harness == "pi":
        # Reuse the message/content extractor; only these Pi envelopes differ.
        model = obj.get("modelId")
        if obj.get("parentSession"):
            parent_id = path_session_id(harness, str(obj["parentSession"]), {})
        if obj.get("type") == "custom_message":
            message = {"role": "system", "content": obj.get("content")}
        if message and message.get("role") == "toolResult":
            message = {"role": "tool", "content": {"type": "tool_result", "content": message.get("content")}}
        if message and message.get("role") == "bashExecution":
            message = {"role": "tool", "content": [
                {"type": "toolCall", "name": "bash", "arguments": {"command": message.get("command")}},
                {"type": "tool_result", "content": message.get("output")},
            ]}
    if message:
        role = message.get("role") if isinstance(message.get("role"), str) else None
        model = message.get("model") if isinstance(message.get("model"), str) else None
        for kind, name, text in text_from_content(message.get("content")):
            blocks.append((kind, name, text, role))
    cwd = obj.get("cwd") if isinstance(obj.get("cwd"), str) else None
    parent_id = parent_id or (obj.get("parentUuid") if isinstance(obj.get("parentUuid"), str) else None)
    if obj.get("toolUseResult") is not None:
        emitted_results = "\n".join(text for kind, _, text, _ in blocks if kind == "tool_result")
        if emitted_results:
            # Claude writes toolUseResult as a JSON mirror of message.content's tool_result;
            # keep only text fragments absent from the already-emitted message tool_result.
            for fragment in _extract_tool_result_strings(obj.get("toolUseResult")):
                if fragment.strip() and fragment.strip() not in emitted_results:
                    blocks.append(("tool_result", None, fragment, "tool"))
        else:
            for kind, name, text in text_from_content(
                {"type": "tool_result", "result": obj.get("toolUseResult")}
            ):
                blocks.append((kind, name, text, "tool"))
    if obj.get("summary") and isinstance(obj.get("summary"), str):
        blocks.append(("summary", None, str(obj["summary"]), "system"))
    return session_id, parent_id, cwd, model, blocks, {"timestamp": timestamp}


def prefix_sha256(path: pathlib.Path, amount: int = 65536) -> str:
    with utils.open_transcript(path) as handle:
        return hashlib.sha256(handle.read(amount)).hexdigest()


# Transcript roots inside a capture's `data` tree: the harness whose transcripts they hold, the
# folder the inventory files them under, and the subfolder every indexed relpath starts with.
TRANSCRIPT_ROOTS = (
    ("claude", "claude", "projects"),
    ("claude", "hook_inbox", "claude"),
    ("codex", "codex", "sessions"),
    ("codex", "codex", "archived_sessions"),
    ("pi", "pi", "sessions"),
    ("muse", "muse", "sessions"),
    ("kimi", "kimi", "sessions"),
    ("antigravity", "antigravity", "antigravity/brain"),
    ("antigravity", "antigravity", "antigravity-cli/brain"),
)


def indexable_jsonl(stage: pathlib.Path) -> Iterator[Tuple[str, pathlib.Path, str]]:
    """Yield every transcript, and the `.pre-import` original Claude Desktop keeps beside one it rewrote."""
    def _walk(dir_path: str, rel_prefix: str) -> Iterator[Tuple[str, str, str]]:
        with os.scandir(dir_path) as it:
            entries = sorted(it, key=lambda item: item.name)
        for entry in entries:
            name = entry.name
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            if entry.is_dir(follow_symlinks=False):
                yield from _walk(entry.path, rel)
            elif entry.is_file(follow_symlinks=True):
                yield entry.path, name, rel

    for harness, folder, subfolder in TRANSCRIPT_ROOTS:
        relative_base = stage / "data" / folder
        root = relative_base / subfolder
        if not root.is_dir():
            continue
        if harness == "antigravity":
            # Its complete logs lie at one depth among ten thousand folders of step outputs. The compact
            # `transcript.jsonl` and `chunks/*.jsonl` beside them repeat the same sessions.
            for path in sorted(root.glob("*/.system_generated/logs/transcript_full.jsonl")):
                yield harness, path, path.relative_to(relative_base).as_posix()
            continue
        for full_path, name, relative in _walk(str(root), subfolder):
            if not name.endswith(TRANSCRIPT_SUFFIXES) or ".sync-conflict-" in name:
                continue
            # Muse approval-review logs replay the reviewed tool call;
            # they stay in raw capture without becoming search sessions.
            if harness == "muse" and "/approval-review/" in relative:
                continue
            if harness == "kimi":
                if name != "wire.jsonl":
                    continue
                parts = relative.split("/")
                if len(parts) < 3 or parts[-3] != "agents":
                    continue
            yield harness, pathlib.Path(full_path), utils.transcript_relpath(relative)


def purge_excluded_sessions(config: Dict[str, Any], conn: sqlite3.Connection, excluded_files=()) -> int:
    """Remove derived search material if an exclusion is added after indexing."""
    is_excluded_ws = make_workspace_checker(config)
    rows = list(conn.execute("SELECT * FROM sessions"))
    excluded = {
        (row["harness"], row["session_id"])
        for row in rows if is_excluded_ws(row["cwd"])
    }
    # A rollout may acquire private workspace metadata after its public prefix
    # was indexed. Include owners of kept originals and other source variants.
    for harness, relative in excluded_files:
        if not conn.execute("SELECT 1 FROM indexed_files WHERE harness=? AND relpath=?",
                            (harness, relative)).fetchone():
            continue
        for table in ("sessions", "blocks", "reasoning_occurrences", "usage"):
            excluded.update((harness, row[0]) for row in conn.execute(
                f"SELECT session_id FROM {table} WHERE harness=? AND source_relpath=?",
                (harness, relative),
            ))
    # Child rollouts may record no workspace of their own; follow parents.
    changed = True
    while changed:
        changed = False
        for row in rows:
            key = (row["harness"], row["session_id"])
            if key not in excluded and (row["harness"], row["parent_id"]) in excluded:
                excluded.add(key)
                changed = True
    targets = [row for row in rows if (row["harness"], row["session_id"]) in excluded]
    names = set(excluded_files)
    for row in targets:
        key = (row["harness"], row["session_id"])
        block_ids = conn.execute(
            "SELECT block_id FROM blocks WHERE harness=? AND session_id=?", key
        ).fetchall()
        conn.executemany("DELETE FROM blocks_fts WHERE block_id=?", block_ids)
        relpaths = {str(row["source_relpath"] or "")}
        # Every file that fed the session: a kept original and subagent files included.
        for table in ("blocks", "reasoning_occurrences", "usage"):
            relpaths.update(str(item[0]) for item in conn.execute(
                f"SELECT source_relpath FROM {table} WHERE harness=? AND session_id=?", key
            ))
        conn.execute("DELETE FROM blocks WHERE harness=? AND session_id=?", key)
        conn.execute("DELETE FROM references_found WHERE harness=? AND session_id=?", key)
        conn.execute("DELETE FROM summary_jobs WHERE harness=? AND session_id=?", key)
        conn.execute("DELETE FROM reasoning_occurrences WHERE harness=? AND session_id=?", key)
        conn.execute("DELETE FROM usage WHERE harness=? AND session_id=?", key)
        names.update((row["harness"], relpath + suffix) for relpath in relpaths for suffix in ("", ".zst"))
        conn.execute("DELETE FROM sessions WHERE harness=? AND session_id=?", key)
        if row["capsule_path"]:
            with contextlib.suppress(OSError):
                pathlib.Path(row["capsule_path"]).unlink()
    orphans = conn.execute(
        "SELECT payload_id FROM reasoning_payloads p WHERE NOT EXISTS "
        "(SELECT 1 FROM reasoning_occurrences o WHERE o.payload_id=p.payload_id)"
    ).fetchall()
    conn.executemany("DELETE FROM reasoning_fts WHERE rowid=?", orphans)
    conn.executemany("DELETE FROM reasoning_payloads WHERE payload_id=?", orphans)
    # The inventory would list a file that is now left out as deleted, by its name.
    for table in ("indexed_files", "reasoning_scan_state", "transcript_workspaces", "files", "latest_files"):
        conn.executemany(f"DELETE FROM {table} WHERE harness=? AND relpath=?", names)
    conn.commit()
    return len(targets)


_HEX_RUNS = bytes(120 if chr(code) in "0123456789abcdefABCDEF" else 32 for code in range(256))


def find_references(text: str) -> List[Tuple[str, str]]:
    """GitHub links and commit hashes of 12 to 40 digits named in a text, each once."""
    values: List[Tuple[str, str]] = []
    if "github.com/" in text.lower():
        values += [("github_pr", match.group(0)) for match in GITHUB_PR_RE.finditer(text)]
        values += [("github_issue", match.group(0)) for match in GITHUB_ISSUE_RE.finditer(text)]
    # Every hex digit becomes "x", so a byte search finds long runs far faster than a regex.
    raw = text.encode("utf-8", "surrogatepass")
    runs = raw.translate(_HEX_RUNS)
    start = runs.find(b"x" * 12)
    while start >= 0:
        end = runs.find(b" ", start)
        end = len(runs) if end < 0 else end
        if end - start <= 40:
            values.append(("commit", raw[start:end].decode("ascii").lower()))
        start = runs.find(b"x" * 12, end)
    return list(dict.fromkeys(values))


def insert_references(
    conn: sqlite3.Connection,
    harness: str,
    rows: Iterable[Tuple[str, str, str, int]],
    current_capture: str,
) -> None:
    """Record each (session, kind, value, block) reference, keeping the first block that named it."""
    conn.executemany(
        """
        INSERT INTO references_found(harness,session_id,kind,value,first_block_id,last_seen_capture)
        VALUES(?,?,?,?,?,?)
        ON CONFLICT(harness,session_id,kind,value) DO UPDATE SET
            last_seen_capture=excluded.last_seen_capture
        """,
        ((harness, *row, current_capture) for row in rows),
    )


def write_receipts(
    conn: sqlite3.Connection,
    harness: str,
    relative: str,
    session_id: Optional[str],
    steps: Sequence[Dict[str, Any]],
    replace: bool,
) -> int:
    """Write a file's own receipts: replacing drops its rows first, else each updates by identity."""
    if replace:
        conn.execute("DELETE FROM usage WHERE harness=? AND source_relpath=?", (harness, relative))
    rows = [
        (harness, session_id, relative, step["identity"], step["line"], step["timestamp"], step["model"],
         step["input"], step["cached"], step["cache_write"], step["output"], step["reasoning"])
        for step in steps if step["ownership"] == "native"
    ]
    conn.executemany(
        """
        INSERT OR REPLACE INTO usage(
            harness,session_id,source_relpath,identity,line_no,timestamp,model,
            input_tokens,cached_tokens,cache_write_tokens,output_tokens,reasoning_tokens
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        rows,
    )
    return len(rows)


def _indexable_from_stage_entries(
    stage_entries: Sequence[Tuple[str, str, str, os.stat_result]],
) -> List[Tuple[str, pathlib.Path, str, os.stat_result]]:
    """Filter pre-walked stage_entries into exact TRANSCRIPT_ROOTS order without re-walking disk."""
    buckets: List[List[Tuple[str, pathlib.Path, str, os.stat_result]]] = [[] for _ in TRANSCRIPT_ROOTS]
    root_matchers = [
        (idx, harness, folder, subfolder + "/")
        for idx, (harness, folder, subfolder) in enumerate(TRANSCRIPT_ROOTS)
    ]
    for folder, relative, full_path, info in stage_entries:
        mode = info.st_mode
        if stat.S_ISDIR(mode):
            continue
        name = relative.rsplit("/", 1)[-1]
        if not name.endswith(TRANSCRIPT_SUFFIXES) or ".sync-conflict-" in name:
            continue
        matched_idx = -1
        matched_harness = ""
        for idx, harness, target_folder, prefix in root_matchers:
            if folder == target_folder and relative.startswith(prefix):
                matched_idx = idx
                matched_harness = harness
                break
        if matched_idx < 0:
            continue
        if matched_harness == "muse" and "/approval-review/" in relative:
            continue
        if matched_harness == "kimi":
            if name != "wire.jsonl":
                continue
            parts = relative.split("/")
            if len(parts) < 3 or parts[-3] != "agents":
                continue
        path = pathlib.Path(full_path)
        if stat.S_ISLNK(mode):
            try:
                info = path.stat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
        elif not stat.S_ISREG(mode):
            continue
        if matched_harness == "antigravity" and not antigravity.is_transcript_path(path):
            continue
        buckets[matched_idx].append((matched_harness, path, utils.transcript_relpath(relative), info))
    result: List[Tuple[str, pathlib.Path, str, os.stat_result]] = []
    for bucket in buckets:
        result.extend(bucket)
    return result


class Transcript(NamedTuple):
    """One file to index, with everything a worker process needs to read it."""

    harness: str
    path: pathlib.Path
    relative: str
    stored: str  # The catalog's name for it: `relative`, below the device it was pulled from.
    info: Any
    prior: Optional[Tuple[str, int, int]]  # Prefix hash, byte offset and line number already indexed.
    upgrade: bool
    cutoff: str
    sidecar: Dict[str, Any]

    @property
    def unread(self) -> int:
        return max(0, self.info.st_size - (self.prior[1] if self.prior else 0))


class Block(NamedTuple):
    session_id: str
    line_no: int
    block_index: int
    timestamp: Optional[str]
    role: Optional[str]
    kind: str
    tool_name: Optional[str]
    text: str
    digest: str
    references: List[Tuple[str, str]]


def scan_transcript(task: Transcript) -> Dict[str, Any]:
    """Read one transcript's new events into rows. It never sees the catalog, so any process can run it."""
    harness, relative, sidecar = task.harness, task.relative, task.sidecar
    workspaces: Optional[Dict[str, None]] = None if task.stored == relative else {}
    try:
        info = utils.transcript_stat(task.path, task.info)
        handle = utils.open_transcript(task.path)
    except OSError as exc:
        return {"error": str(exc)}
    with handle:
        prefix = hashlib.sha256(handle.read(65536)).hexdigest()
        resumed = task.prior is not None and task.prior[0] == prefix and info.st_size >= task.prior[1]
        indexed = task.prior[1] if resumed else 0
        start, line_no = (indexed, task.prior[2]) if resumed and not task.upgrade else (0, 0)
        # Model-call receipts come from the canonical file alone; a kept original would double them.
        usage = UsageIndex() if source_variant(relative) == "canonical" else None
        if usage is not None and start and harness == "codex":
            # A resumed scan still needs the rollout's own identity to leave inherited receipts out.
            handle.seek(0)
            with contextlib.suppress(Exception):
                usage.provenance(json.loads(handle.readline()), 1)
        handle.seek(start)
        end, session_id, last_model = start, None, None
        sessions: Dict[str, Dict[str, Any]] = {}
        blocks: List[Block] = []
        digests: Set[str] = set()
        for raw in handle:
            if not raw.endswith(b"\n"):
                break  # Still being written: the next capture reads the whole line.
            end += len(raw)
            line_no += 1
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            if workspaces is not None:
                workspaces.update(dict.fromkeys(workspace_values(obj)))
            session_id, parent_id, cwd, model, found, metadata = extract_event(harness, relative, obj)
            timestamp = metadata.get("timestamp")
            last_model = model or last_model
            if usage is not None:
                usage.consume(harness, obj, line_no, [], last_model)
            # Replay only tool calls in a previously indexed prefix. Calls
            # predating a legacy cutoff also belong in this complete tool
            # index; other old content stays in its historical index.
            tools_only = task.upgrade and end <= indexed or (
                not resumed and task.cutoff and not after_cutoff(timestamp, task.cutoff)
            )
            if tools_only and not any(block[0] == "tool_call" for block in found):
                continue
            seen = sessions.setdefault(session_id, {})
            for field, value in (
                ("parent_id", sidecar.get("parent_id") or parent_id),
                ("root_id", sidecar.get("root_id") or metadata.get("root_id")),
                ("cwd", cwd or sidecar.get("cwd")),
                ("model", model),
            ):
                if value:
                    seen[field] = value
            if timestamp:
                seen["started_utc"] = min(seen.get("started_utc") or str(timestamp), str(timestamp))
                seen["ended_utc"] = max(seen.get("ended_utc") or str(timestamp), str(timestamp))
            for index, (kind, tool_name, text, role) in enumerate(found):
                if tools_only and kind != "tool_call" or not text or not text.strip():
                    continue
                digest = utils.sha256_text(text)
                if digest not in digests:
                    digests.add(digest)
                    blocks.append(Block(session_id, line_no, index, timestamp, role, kind, tool_name, text, digest,
                                        find_references(text)))
    return {
        "size_bytes": info.st_size, "mtime_ns": info.st_mtime_ns, "prefix_sha256": prefix, "resumed": resumed,
        "start": start, "byte_offset": end, "line_no": line_no, "session_id": session_id, "sessions": sessions,
        "blocks": blocks, "receipts": [] if usage is None else usage.steps, "workspaces": workspaces,
    }


def outdated(conn: sqlite3.Connection, device: str) -> bool:
    """Whether an older extractor read any transcript pulled from a device."""
    return conn.execute(
        "SELECT 1 FROM indexed_files WHERE (tool_calls_version<? OR usage_version<?) AND relpath LIKE ? LIMIT 1",
        (TOOL_CALLS_VERSION, USAGE_VERSION, f"devices/{device}/%"),
    ).fetchone() is not None


def _pending_transcripts(
    config: Dict[str, Any],
    conn: sqlite3.Connection,
    stage: pathlib.Path,
    stage_entries: Optional[Sequence[Tuple[str, str, str, os.stat_result]]],
    device: str,
) -> List[Transcript]:
    """Every transcript that changed since it was last indexed, or was read by an older extractor."""
    if stage_entries is not None:
        transcripts = _indexable_from_stage_entries(stage_entries)
    else:
        transcripts = [(harness, path, relative, path.stat()) for harness, path, relative in indexable_jsonl(stage)]
    prior_indexed = {
        (str(row["harness"]), str(row["relpath"])): row for row in conn.execute("SELECT * FROM indexed_files")
    }
    # Hook micro-checkpoints mirror live Claude transcripts under unique
    # timestamps. Keep them in raw restic archives, but skip indexing
    # duplicate blocks when the canonical projects/ transcript is present.
    canonical_claude_sessions = {
        path_session_id("claude", relative, {})
        for harness, _, relative, _ in transcripts
        if harness == "claude" and relative.startswith("projects/")
    }
    surfaces: Dict[str, Dict[str, Dict[str, Any]]] = {}
    pending = []
    for harness, path, relative, info in transcripts:
        if harness == "claude" and relative.startswith("claude/"):
            if relative.split("/")[1].lower() in canonical_claude_sessions:
                continue
        stored = f"devices/{device}/data/{harness}/{relative}" if device else relative
        prior = prior_indexed.get((harness, stored))
        upgrade = prior is not None and (
            prior["tool_calls_version"] < TOOL_CALLS_VERSION or prior["usage_version"] < USAGE_VERSION
        )
        if prior is not None and not upgrade and utils.transcript_unchanged(
            path, info, prior["size_bytes"], prior["mtime_ns"]
        ):
            continue
        sidecar: Dict[str, Any] = {}
        if harness == "antigravity":
            coords = antigravity.transcript_coordinates(path)
            if coords is not None:
                root, surface, conversation = coords
                if surface not in surfaces:
                    surfaces[surface] = antigravity.load_surface_metadata(root, surface)
                sidecar = surfaces[surface].get(conversation, {})
        pending.append(Transcript(
            harness, path, relative, stored, info,
            None if prior is None else (prior["prefix_sha256"], int(prior["byte_offset"]), int(prior["line_no"])),
            upgrade, str(config["sources"].get(harness, {}).get("legacy_cutoff_utc") or ""), sidecar,
        ))
    return pending


SESSION_FIELDS = (
    "parent_id", "root_id", "cwd", "model", "started_utc", "ended_utc",
    "first_prompt", "latest_user", "latest_assistant",
)


def _session_state(conn: sqlite3.Connection, harness: str, session_id: str) -> Dict[str, Any]:
    existing = conn.execute(
        "SELECT * FROM sessions WHERE harness=? AND session_id=?", (harness, session_id)
    ).fetchone()
    state = {field: existing[field] if existing else None for field in SESSION_FIELDS}
    state["tool_counts"] = {}
    if existing and existing["tool_counts_json"]:
        with contextlib.suppress(Exception):
            state["tool_counts"] = json.loads(existing["tool_counts_json"])
    return state


def index_capture(
    config: Dict[str, Any],
    conn: sqlite3.Connection,
    stage: pathlib.Path,
    current_capture: str,
    inventory_rows: List[Dict[str, Any]],
    *,
    stage_entries: Optional[Sequence[Tuple[str, str, str, os.stat_result]]] = None,
    device: str = "",
) -> Dict[str, int]:
    """Append evidence and backfill old tool calls, retaining hit IDs.

    `device` names the other device whose pulled sessions `stage` holds.
    A capture is one transaction. Only a backlog of many gigabytes, such as a
    new device's first one, is split: a single log that long slows every write.
    """
    stats = {"files_scanned": 0, "files_backfilled": 0, "tool_calls_added": 0, "model_calls_added": 0}
    hashes = {
        (row["harness"], row["relpath"]): row.get("sha256")
        for row in inventory_rows
        if row["change_kind"] != "deleted"
    }
    batch: List[Transcript] = []
    unread = 0
    for task in _pending_transcripts(config, conn, stage, stage_entries, device):
        batch.append(task)
        unread += task.unread
        if unread > 2 << 30:
            _index_batch(config, conn, current_capture, hashes, batch, stats)
            batch, unread = [], 0
    if batch:
        _index_batch(config, conn, current_capture, hashes, batch, stats)
    return stats


def _index_batch(
    config: Dict[str, Any],
    conn: sqlite3.Connection,
    current_capture: str,
    hashes: Dict[Tuple[str, str], Any],
    pending: List[Transcript],
    stats: Dict[str, int],
) -> None:
    with conn:
        changed_sessions: set = set()
        session_state: Dict[Tuple[str, str], Dict[str, Any]] = {}
        latest: Dict[Tuple[str, Tuple[str, str]], str] = {}
        # Large batches, merged by merge_fulltext while the capture waits on something else.
        for option, value in (("hashsize", 1 << 28), ("automerge", 0)):
            conn.execute("INSERT INTO blocks_fts(blocks_fts,rank) VALUES(?,?)", (option, value))
        next_id = conn.execute("SELECT COALESCE(MAX(block_id),0)+1 FROM blocks").fetchone()[0]
        excluded = make_workspace_checker(config)
        scans = utils.parallel(scan_transcript, pending, sum(task.unread for task in pending))
        for task, scan in zip(pending, scans):
            harness, relative = task.harness, task.stored
            if "error" in scan:  # One unreadable transcript must not stop the others; the next run retries it.
                utils.progress(f"index: skipped {relative}: {scan['error']}")
                continue
            if scan["workspaces"] is not None:  # Pulled: a capture already checked this device's own files.
                before = conn.execute(
                    "SELECT workspaces_json FROM transcript_workspaces WHERE harness=? AND relpath=?", (harness, relative),
                ).fetchone() if scan["start"] else None
                workspaces = [*dict.fromkeys([*(json.loads(before[0]) if before else ()), *scan["workspaces"]])]
                if any(map(excluded, workspaces)):
                    continue
                remember_workspaces(conn, [(
                    harness, relative, scan["size_bytes"], scan["mtime_ns"], scan["byte_offset"],
                    scan["prefix_sha256"], json.dumps(workspaces, ensure_ascii=False),
                )])
            stats["files_scanned"] += 1
            stats["files_backfilled"] += task.upgrade
            # A continued file keeps the first coordinate of every text; a rewritten one adds its new coordinates.
            identity = operator.itemgetter(2) if scan["resumed"] else tuple
            known = {
                identity(row) for row in conn.execute(
                    "SELECT line_no,block_index,text_sha256 FROM blocks WHERE harness=? AND source_relpath=?",
                    (harness, relative),
                )
            }
            fresh = [
                block for block in scan["blocks"]
                if identity((block.line_no, block.block_index, block.digest)) not in known
            ]
            conn.executemany(
                """
                INSERT INTO blocks(
                    block_id,harness,session_id,source_relpath,line_no,block_index,timestamp,
                    role,kind,tool_name,text,text_sha256,capture_id
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    (block_id, harness, block.session_id, relative, *block[1:9], current_capture)
                    for block_id, block in enumerate(fresh, next_id)
                ),
            )
            conn.execute(
                "INSERT INTO blocks_fts(rowid,text) SELECT block_id,text FROM blocks WHERE block_id>=?", (next_id,)
            )
            insert_references(conn, harness, (
                (block.session_id, *reference, block_id)
                for block_id, block in enumerate(fresh, next_id) for reference in block.references
            ), current_capture)
            next_id += len(fresh)
            stats["tool_calls_added"] += sum(block.kind == "tool_call" for block in fresh)
            # A kept original indexes its events at their own coordinate; the session row,
            # capsule and viewer sidebar follow the canonical file alone.
            canonical = source_variant(relative) == "canonical"
            for session_id, seen in scan["sessions"].items() if canonical else ():
                key = (harness, session_id)
                state = session_state.get(key) or session_state.setdefault(key, _session_state(conn, *key))
                started, ended = state["started_utc"], state["ended_utc"]
                state.update(seen, source_relpath=relative)
                if started:
                    state["started_utc"] = min(started, state["started_utc"])
                if ended:
                    state["ended_utc"] = max(ended, state["ended_utc"])
            for block in fresh if canonical else ():
                key = (harness, block.session_id)
                state = session_state[key]
                changed_sessions.add(key)
                if block.role == "user" and block.kind not in {"tool_result", "tool_call"}:
                    state["first_prompt"] = state["first_prompt"] or utils.compact(block.text, 4000)
                    latest["latest_user", key] = block.text
                elif block.role == "assistant":
                    latest["latest_assistant", key] = block.text
                if block.kind == "tool_call" or block.tool_name:
                    name = block.tool_name or "unknown"
                    state["tool_counts"][name] = int(state["tool_counts"].get(name, 0)) + 1
            if canonical:
                # A scan from the top replaces the file's rows; a resumed one adds or updates by identity.
                stats["model_calls_added"] += write_receipts(
                    conn, harness, relative, scan["session_id"], scan["receipts"], not scan["start"],
                )
            conn.execute(
                """
                INSERT INTO indexed_files(harness,relpath,size_bytes,mtime_ns,byte_offset,line_no,prefix_sha256,last_capture,tool_calls_version,usage_version)
                VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(harness,relpath) DO UPDATE SET
                    size_bytes=excluded.size_bytes,mtime_ns=excluded.mtime_ns,
                    byte_offset=excluded.byte_offset,line_no=excluded.line_no,
                    prefix_sha256=excluded.prefix_sha256,last_capture=excluded.last_capture,
                    tool_calls_version=excluded.tool_calls_version,usage_version=excluded.usage_version
                """,
                (harness, relative, scan["size_bytes"], scan["mtime_ns"], scan["byte_offset"], scan["line_no"],
                 scan["prefix_sha256"], current_capture, TOOL_CALLS_VERSION, USAGE_VERSION),
            )
        for (field, key), text in latest.items():
            session_state[key][field] = utils.compact(text, 4000 if field == "latest_user" else 5000)
        conn.executemany(
            """
            INSERT INTO sessions(
                harness,session_id,parent_id,root_id,cwd,model,started_utc,ended_utc,
                first_prompt,latest_user,latest_assistant,tool_counts_json,source_relpath,
                source_sha256,updated_capture
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(harness,session_id) DO UPDATE SET
                parent_id=COALESCE(excluded.parent_id,sessions.parent_id),
                root_id=COALESCE(excluded.root_id,sessions.root_id),
                cwd=COALESCE(excluded.cwd,sessions.cwd),
                model=COALESCE(excluded.model,sessions.model),
                started_utc=COALESCE(sessions.started_utc,excluded.started_utc),
                ended_utc=COALESCE(excluded.ended_utc,sessions.ended_utc),
                first_prompt=COALESCE(sessions.first_prompt,excluded.first_prompt),
                latest_user=COALESCE(excluded.latest_user,sessions.latest_user),
                latest_assistant=COALESCE(excluded.latest_assistant,sessions.latest_assistant),
                tool_counts_json=excluded.tool_counts_json,
                source_relpath=excluded.source_relpath,
                source_sha256=excluded.source_sha256,
                updated_capture=excluded.updated_capture
            """,
            (
                (harness, session_id, *(state[field] for field in SESSION_FIELDS),
                 json.dumps(state["tool_counts"], sort_keys=True), state["source_relpath"],
                 hashes.get((harness, state["source_relpath"])), current_capture)
                for (harness, session_id), state in session_state.items()
            ),
        )
        for key in changed_sessions:
            reports.generate_capsule(config, conn, key[0], key[1], current_capture)


def merge_fulltext(conn: sqlite3.Connection) -> None:
    """Fold a bounded part of the newest search segments together, so queries stay fast."""
    with conn:
        conn.execute("INSERT INTO blocks_fts(blocks_fts,rank) VALUES('merge',8000)")
