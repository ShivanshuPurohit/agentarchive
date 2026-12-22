# Your sessions on every device

Your devices share one folder, for example on Google Drive. `agent-archive backup` uploads
the sessions made on the device it runs on and fetches everyone else's. Each device then
searches all of them from its own disk, online or not.

- **Shared:** the session folders, with transcripts, tool output and Claude's project notes,
  and the titles and workspaces of Antigravity sessions.
- **Never shared:** logins, settings, prompt histories, app databases, the search index, and
  everything under `excluded_workspaces`.
- **Where they appear:** in `search`, `context` and the viewer. The Claude and Codex apps
  still list only their own device's sessions.

The shared folder is an encrypted, deduplicated [restic](https://restic.net) repository, so
a session is uploaded once and later only what was added to it. A session you delete on one
device stays available on the others.

## Google Drive, once

1. Install [rclone](https://rclone.org/install/), on a Mac with `brew install rclone`.
2. [Make your own Google client ID](https://rclone.org/drive/#making-your-own-client-id) and
   publish its app. An app left in testing is signed out by Google every week.
3. Sign in. A browser opens:

```bash
rclone config create gdrive drive scope=drive.file client_id=YOUR_ID client_secret=YOUR_SECRET
```

With the scope `drive.file`, rclone reaches only the files it created itself.

## The first device

```bash
agent-archive configure-offsite rclone:gdrive:agentarchive
```

It asks for a new password. Every device needs that same one, and nobody can open the folder
without it. Nothing is uploaded until the next backup:

```bash
agent-archive backup
```

Any other folder restic can open works the same way, such as `/Volumes/DISK/agentarchive`.

## Each further device

On Linux, or in WSL on Windows:

1. Install rclone and restic 0.19 or newer. Ubuntu's own restic is too old, so take
   [restic's](https://github.com/restic/restic/releases).
2. Copy `~/.config/rclone/rclone.conf` from the first device. It holds the Google sign-in, so
   treat it like a password. The new device then needs no sign-in of its own.
3. Install AgentArchive from a checkout of this repository:

```bash
python3 agent_archive.py install
```

4. Set `excluded_workspaces` in `~/.local/share/AgentArchive/config.json` before the first
   backup. Each device keeps its own list: it decides what that device shares, and what it
   shows of the others' sessions.
5. Connect it with the same password, then back up:

```bash
agent-archive configure-offsite rclone:gdrive:agentarchive
```

```bash
agent-archive backup
```

6. Tell the agents there about it, in `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md`: "Search
   earlier sessions from all devices with `~/.local/bin/agent-archive search 'QUERY'`."

The first backup there downloads every session so far. After that only new ones move.
`agent-archive pull` fetches without backing up.

## Good to know

- Do not copy AgentArchive's own state folder to another device. It holds the identity that
  tells the devices apart.
- Each harness has one folder per device, `sources.HARNESS.root` in the configuration. If
  you run an agent on Windows itself instead of in WSL, point it at
  `/mnt/c/Users/example/.claude`, for example.
- Never run restic's `forget` or `prune` on the shared folder: it also holds sessions that no
  device has as a file any more. `agent-archive prune` cleans only the local repository.
- If a device is offline during a backup, the backup itself still succeeds. The next one
  uploads what is missing.
- If everything else is lost, restic alone can restore any device's sessions. `restic
  snapshots` lists the device names:

```bash
restic -r rclone:gdrive:agentarchive restore latest --host DEVICE --target sessions
```
