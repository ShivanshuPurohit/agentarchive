"""Default configuration and state-root resolution."""

from __future__ import annotations

import pathlib
import shlex
import shutil
from typing import Any, Dict, Optional, Tuple

from . import common as utils
from .common import DEFAULT_STATE, HOME, KEYCHAIN_ACCOUNT, KEYCHAIN_SERVICE, LABEL_CAPTURE, LABEL_VERIFY, MACOS


def default_config(state: pathlib.Path = DEFAULT_STATE) -> Dict[str, Any]:
    return {
        "schema_version": 1,
        "state_root": str(state),
        "restic_binary": shutil.which("restic") or "restic",
        "restic_host": "agentarchive",
        "keychain_service": KEYCHAIN_SERVICE,
        "keychain_account": KEYCHAIN_ACCOUNT,
        "launchd_labels": {"capture": LABEL_CAPTURE, "verify": LABEL_VERIFY},
        "local_repository": str(state / "repository"),
        "password_command": (
            f"/usr/bin/security find-generic-password -a {KEYCHAIN_ACCOUNT} -s {KEYCHAIN_SERVICE} -w"
            if MACOS else f"cat {shlex.quote(str(state / 'repository-password'))}"
        ),
        "capture_schedule": {"Hour": 12, "Minute": 15},
        "require_ac_power": False,
        "verify_require_ac_power": True,
        "skip_low_power_mode": True,
        "hook_coalesce_seconds": 300,
        "excluded_workspaces": [],
        "sources": {
            "claude": {
                "root": str(HOME / ".claude"),
                "paths": [
                    "projects",
                    "file-history",
                    "tasks",
                    "jobs",
                    "plans",
                    "paste-cache",
                    "image-cache",
                    "downloads",
                    "agents",
                    "commands",
                    "skills",
                    "rules",
                    "workflows",
                    "plugins/data",
                    "plugins/marketplaces",
                    "history.jsonl",
                    "stats-cache.json",
                    "settings.json",
                    "CLAUDE.md",
                    "statusline-command.sh",
                    ".claude.json",
                ],
                "excluded": [
                    "cache and plugin installation cache",
                    "debug and telemetry logs",
                    "daemon state and live session locks",
                    "authentication caches and provider credential files",
                    "shell snapshots and environment dumps",
                ],
                "sqlite": [],
                "legacy_cutoff_utc": "",
            },
            "codex": {
                "root": str(HOME / ".codex"),
                "paths": [
                    "sessions",
                    "archived_sessions",
                    "attachments",
                    "memories",
                    "automations",
                    "rules",
                    "skills",
                    "visualizations",
                    "pets",
                    "history.jsonl",
                    "session_index.jsonl",
                    ".codex-global-state.json",
                    ".codex-global-state.json.bak",
                    "AGENTS.md",
                    "config.toml",
                    "config.toml.bak",
                    "version.json",
                    "internal_storage.json",
                ],
                "excluded": [
                    "auth.json and browser credentials",
                    "browser and computer-use runtime profiles",
                    "plugin, model, and vendor caches",
                    "temporary IPC, process-manager, and node runtime state",
                    "shell environment snapshots",
                    "codex logs_2.sqlite (high-churn log database; leaving it uncaptured bounds restic snapshot growth)",
                ],
                "sqlite": [
                    "goals_1.sqlite",
                    "memories_1.sqlite",
                    "queue_1.sqlite",
                    "state_5.sqlite",
                    "thread_history_1.sqlite",
                    "sqlite/codex-dev.db",
                    "sqlite/codex-history-snapshots-dev.db",
                    "sqlite/goals_1.sqlite",
                    "sqlite/memories_1.sqlite",
                    "sqlite/state_5.sqlite",
                ],
                "legacy_cutoff_utc": "",
            },
            "pi": {
                "root": str(HOME / ".pi" / "agent"),
                "paths": ["sessions"],
                "excluded": ["credentials, configuration, and runtime caches"],
                "sqlite": [],
                "legacy_cutoff_utc": "",
            },
            "muse": {
                "root": str(HOME / ".local" / "share" / "muse"),
                "paths": ["sessions", "tui-history.jsonl", "skills"],
                "excluded": [
                    "auth and credential material under ~/.config/muse",
                    "runtime daemon sockets, leases, and live session-registry locks",
                    "plugins cache and local-tracing bootstrap logs",
                ],
                "sqlite": ["session-index.db"],
                "legacy_cutoff_utc": "",
            },
            "kimi": {
                "root": str(HOME / ".kimi-code"),
                "paths": ["sessions"],
                "excluded": ["credentials, configuration, and runtime state outside session storage"],
                "sqlite": [],
                "legacy_cutoff_utc": "",
            },
            "antigravity": {
                "root": str(HOME / ".gemini"),
                "paths": [
                    "antigravity/brain",
                    "antigravity/annotations",
                    "antigravity-cli/brain",
                    "antigravity-cli/annotations",
                    "antigravity-cli/history.jsonl",
                ],
                "excluded": [
                    "OAuth credentials, account state, and settings under ~/.gemini",
                    "per-conversation binary SQLite stores under conversations/",
                    "caches, daemon sockets, updater, presence, crash dumps, and runtime logs",
                ],
                "sqlite": [
                    "antigravity/conversation_summaries.db",
                    "antigravity-cli/conversation_summaries.db",
                ],
                "legacy_cutoff_utc": "",
            },
        },
        "legacy_workspaces": [],
        "legacy_indexes": [],
        "offsite": {
            "enabled": False,
            "repository": "",
            "password_command": "",
            "environment": {},
        },
    }


def load_config(path: pathlib.Path) -> Dict[str, Any]:
    config = utils.read_json(path)
    if not isinstance(config, dict):
        raise RuntimeError(f"missing or invalid configuration: {path}")
    return config


def state_root(config: Dict[str, Any]) -> pathlib.Path:
    return pathlib.Path(config["state_root"]).expanduser().resolve()


def raw_path(config: Dict[str, Any], harness: str, relpath: str) -> pathlib.Path:
    """The file behind an indexed transcript: this device's own, or its copy pulled from another device."""
    pulled = relpath.startswith("devices/")
    path = pathlib.Path(config["state_root"] if pulled else config["sources"][harness]["root"]).expanduser() / relpath
    packed = path.with_name(f"{path.name}.zst")
    return packed if harness == "codex" and not path.exists() and packed.exists() else path


def raw_coordinate(config: Dict[str, Any], path: pathlib.Path) -> Optional[Tuple[str, str]]:
    """The harness and indexed path of a transcript file: the inverse of raw_path."""
    roots = [(harness, pathlib.Path(source["root"]).expanduser().resolve()) for harness, source in config["sources"].items()]
    state = state_root(config)
    pulled = path.relative_to(state).parts if state / "devices" in path.parents else ()
    if len(pulled) > 4:  # devices/DEVICE/data/HARNESS/...
        roots.insert(0, (pulled[3], state))
    for harness, root in roots:
        if root in path.parents:
            return harness, utils.transcript_relpath(path.relative_to(root).as_posix())
    return None


def launchd_labels(config: Dict[str, Any]) -> Tuple[str, str]:
    labels = config.get("launchd_labels") or {}
    return labels.get("capture", LABEL_CAPTURE), labels.get("verify", LABEL_VERIFY)
