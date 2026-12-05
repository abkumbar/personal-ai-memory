#!/usr/bin/env python3
"""Capture local Claude Code and Codex sessions into the vault.

Each session that has been idle for a while becomes a normalized snapshot in
01-Raw-Exports/<source>/<id>.json, then goes through ingest.py like any export.

Guarantees:
- Only what you typed and the assistant's replies are kept. Tool calls and results, thinking,
  shell output, slash-command output, injected context (system reminders, AGENTS.md,
  environment blocks, IDE context), Codex automation runs (heartbeat prompts and their replies)
  and background sessions (Codex reviewers and subagents, Claude Code sidechains) are left out.
- Snapshots outlive the original files, which Claude Code and Codex may clean up.
- A session still in use (modified within --idle-minutes) is left for a later run.
- Reads the local files only. Nothing is sent anywhere.

Standard library only. Codex files are zstd-compressed and read with the `zstd` binary.
"""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import ingest

CLAUDE_CODE_DIR = Path.home() / ".claude" / "projects"
CODEX_DIR = Path.home() / ".codex"
IDLE_MINUTES = 30
TITLE_CHARS = 80

# Claude Code user messages that are tool or harness output, not something you typed.
CLAUDE_CODE_DROP = re.compile(
    r"\s*<(task-notification|bash-input|bash-stdout|bash-stderr|local-command-stdout|"
    r"local-command-stderr|local-command-caveat|command-name|command-message|command-args|"
    r"system-reminder|user-prompt-submit-hook)\b")
SYSTEM_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>\s*", re.S)
PASTED = re.compile(r'</?pasted_content[^>]*>')
CODEX_REQUEST = "## My request for Codex:"


def message(message_id, parent, sent, sender, text, model=None):
    return {"_id": message_id, "parent_response_id": parent, "create_time": sent,
            "sender": sender, "model": model, "message": text}


def snapshot(session_id, title, messages, cwd=None):
    times = [m["create_time"] for m in messages if m["create_time"]]
    return {"id": session_id, "title": title or first_line(messages), "cwd": cwd,
            "created": min(times) if times else None, "updated": max(times) if times else None,
            "messages": messages}


def first_line(messages):
    for item in messages:
        if item["sender"] == "user" and item["message"].strip():
            return re.sub(r"\s+", " ", item["message"]).strip()[:TITLE_CHARS]
    return "Untitled session"


def read_jsonl(lines):
    for line in lines:
        line = line.strip()
        if line:
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue  # A session being written can end in a partial line.


# --- Claude Code -----------------------------------------------------------

def claude_code_text(record):
    content = record["message"].get("content")
    if isinstance(content, str):
        if record["type"] == "user" and CLAUDE_CODE_DROP.match(content):
            return ""
        text = content
    else:
        text = "\n\n".join(block.get("text") or "" for block in content or []
                           if block.get("type") == "text")
    return PASTED.sub("", SYSTEM_REMINDER.sub("", text)).strip()


def read_claude_code(path):
    """Return a snapshot for one session file, or None if it has nothing you typed."""
    messages, title, ai_title, cwd, previous = [], None, None, None, None
    with path.open(encoding="utf-8") as file:
        for record in read_jsonl(file):
            kind = record.get("type")
            if kind == "custom-title":
                title = record.get("customTitle") or title
            elif kind == "ai-title":
                ai_title = record.get("aiTitle") or record.get("title") or ai_title
            if kind not in ("user", "assistant") or not isinstance(record.get("message"), dict):
                continue
            if record.get("isSidechain") or record.get("isMeta") or record.get("isCompactSummary"):
                continue
            text = claude_code_text(record)
            if not text:
                continue
            cwd = cwd or record.get("cwd")
            messages.append(message(record.get("uuid"), previous, record.get("timestamp"), kind,
                                    text, record["message"].get("model")))
            previous = record.get("uuid")
    if not any(m["sender"] == "user" for m in messages):
        return None
    return snapshot(path.stem, title or ai_title, messages, cwd)


def claude_code_files(root=CLAUDE_CODE_DIR):
    return sorted(root.glob("*/*.jsonl")) if root.is_dir() else []


# --- Codex -----------------------------------------------------------------

def codex_lines(path):
    if path.suffix == ".zst":
        result = subprocess.run(["zstd", "-dcq", str(path)], capture_output=True, check=True)
        return result.stdout.decode("utf-8", errors="replace").splitlines()
    return path.read_text(encoding="utf-8").splitlines()


def codex_titles(root=CODEX_DIR):
    titles = {}
    index = root / "session_index.jsonl"
    if index.exists():
        for record in read_jsonl(index.read_text(encoding="utf-8").splitlines()):
            if record.get("id") and record.get("thread_name"):
                titles[record["id"]] = record["thread_name"]
    return titles


def codex_user_text(item):
    text = "\n\n".join(part.get("text") or "" for part in item.get("content") or []
                       if part.get("type", "").casefold() == "text").strip()
    if text.startswith("<"):  # Automation heartbeats and other injected blocks.
        return ""
    if CODEX_REQUEST in text:  # IDE context first, then what you actually asked.
        text = text.split(CODEX_REQUEST, 1)[1]
    return text.strip()


def is_automation(item):
    return any((part.get("text") or "").lstrip().startswith("<heartbeat")
               for part in item.get("content") or [])


def read_codex(path, titles):
    """Return a snapshot for one rollout file, or None for background or empty sessions."""
    records = list(read_jsonl(codex_lines(path)))
    meta = next((r.get("payload") or {} for r in records if r.get("type") == "session_meta"), None)
    if meta is None or meta.get("parent_thread_id"):
        return None  # Reviewer and subagent threads, not your conversation.
    session_id = meta.get("id") or path.name
    messages, previous, automated = [], None, set()
    for record in records:
        payload = record.get("payload") or {}
        if record.get("type") != "event_msg" or payload.get("type") != "item_completed":
            continue
        item, turn = payload.get("item") or {}, payload.get("turn_id")
        if item.get("type") == "UserMessage":
            sender, text = "user", codex_user_text(item)
            if not text and is_automation(item):
                automated.add(turn)  # Its replies are automation output, not conversation.
        elif (item.get("type") == "AgentMessage" and item.get("phase") != "commentary"
              and turn not in automated):
            sender = "assistant"
            text = "\n\n".join(part.get("text") or "" for part in item.get("content") or []).strip()
            if text.startswith("<heartbeat"):
                continue
        else:
            continue
        if not text:
            continue
        message_id = f"{payload.get('turn_id')}:{item.get('id')}"
        messages.append(message(message_id, previous, record.get("timestamp"), sender, text))
        previous = message_id
    if not any(m["sender"] == "user" for m in messages):
        return None
    return snapshot(session_id, titles.get(session_id), messages, meta.get("cwd"))


def codex_files(root=CODEX_DIR):
    folder = root / "sessions"
    return sorted(folder.rglob("rollout-*.jsonl*")) if folder.is_dir() else []


# --- Capture ---------------------------------------------------------------

def scan(claude_root=CLAUDE_CODE_DIR, codex_root=CODEX_DIR, idle_minutes=IDLE_MINUTES, now=None):
    """Return ([(source, snapshot)], counts) for idle sessions."""
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(minutes=idle_minutes)
    found, counts = [], {}

    def idle(path):
        return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) <= cutoff

    def note(key):
        counts[key] = counts.get(key, 0) + 1

    for path in claude_code_files(claude_root):
        if not idle(path):
            note("claude_code: still active")
            continue
        result = read_claude_code(path)
        note("claude_code: read" if result else "claude_code: nothing you typed")
        if result:
            found.append(("claude_code", result))
    files = codex_files(codex_root)
    if files and shutil.which("zstd") is None and any(p.suffix == ".zst" for p in files):
        raise SystemExit("Codex sessions are zstd-compressed and the zstd command was not found.")
    titles = codex_titles(codex_root)
    for path in files:
        if not idle(path):
            note("codex: still active")
            continue
        try:
            result = read_codex(path, titles)
        except subprocess.CalledProcessError:
            note("codex: unreadable")
            continue
        note("codex: read" if result else "codex: background or empty")
        if result:
            found.append(("codex", result))
    return found, counts


def write_snapshots(found, root):
    """Write snapshots under root/<source>/<id>.json. Returns the number changed."""
    changed = 0
    for source, data in found:
        folder = root / source
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{ingest.sha(data['id'])[:32]}.json"
        content = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
        if path.exists() and path.read_text(encoding="utf-8") == content:
            continue
        ingest.write_atomic(path, content)
        path.chmod(0o600)
        changed += 1
    return changed


LAST_SCAN = "capture_sessions_last.json"


def record_scan(state_dir, counts, imported=None, error=None):
    """Write state/capture_last.json, which the coverage report reads."""
    state_dir.mkdir(parents=True, exist_ok=True)
    data = {"finished": ingest.iso(datetime.now(timezone.utc)), "scan": counts,
            "imported": {f"{source}: {action}": n for (source, action), n in sorted((imported or {}).items())},
            "error": error}
    ingest.write_atomic(state_dir / LAST_SCAN, json.dumps(data, indent=1, sort_keys=True) + "\n")


def run(vault, claude_root=CLAUDE_CODE_DIR, codex_root=CODEX_DIR, state_dir=ingest.STATE_DIR,
        idle_minutes=IDLE_MINUTES, dry_run=False):
    try:
        result, counts = capture(vault, claude_root, codex_root, state_dir, idle_minutes, dry_run)
    except (Exception, SystemExit) as error:
        if not dry_run:
            record_scan(state_dir, {}, error=f"{type(error).__name__}: {error}")
        raise
    if not dry_run:
        record_scan(state_dir, counts, result)
    return result


def capture(vault, claude_root, codex_root, state_dir, idle_minutes, dry_run):
    found, counts = scan(claude_root, codex_root, idle_minutes)
    for key, count in sorted(counts.items()):
        print(f"{key}: {count}")
    if not found:
        return {}, counts
    raw = vault / "01-Raw-Exports"
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary) if dry_run else raw
        if dry_run:  # Earlier snapshots still count, so a dry run sees the same picture.
            for source in ingest.SESSION_SOURCES:
                if (raw / source).is_dir():
                    shutil.copytree(raw / source, root / source)
        changed = write_snapshots(found, root)
        print(f"{'[dry run] ' if dry_run else ''}snapshots written or updated: {changed}")
        exports = [(source, root / source) for source in ingest.SESSION_SOURCES
                   if (root / source).is_dir()]
        return ingest.run(exports, vault, state_dir=state_dir, dry_run=dry_run, via="local"), counts


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--vault", type=Path, default=Path.home() / "personal_chats")
    parser.add_argument("--idle-minutes", type=int, default=IDLE_MINUTES)
    parser.add_argument("--dry-run", action="store_true", help="report without writing")
    args = parser.parse_args()
    run(args.vault, idle_minutes=args.idle_minutes, dry_run=args.dry_run)
    import inbox  # The same 15-minute job files memories saved through MCP save_memory.
    inbox.run(args.vault, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
