#!/usr/bin/env python3
"""File memories saved through MCP save_memory into the vault, for your review.

  python3 inbox.py             file queued saves from state/mcp_inbox/
  python3 inbox.py --dry-run   report only

The gateway queues each save in state/mcp_inbox/ and never touches the vault. This step turns
them into notes in 03-Memories/_inbox/:
- Every note is `access: private` with `origin: mcp_save` and `attribution: mcp_saved`.
  policy.py never auto-approves these: they wait in Pending Review until you approve one by
  setting `access: approved` (or reject it). Only then can publish.py share it.
- The same fact saved twice (same text, ignoring case and spacing) is one note with two
  `saved_at` entries.
- A note you deleted stays deleted: saving the same text again does not bring it back.
- Keyword flags (health, financial, credentials, ...) are applied when the note is made.
- Each queue file is removed once it is filed, and every outcome goes to state/mcp_saves.jsonl
  (hashes and note IDs, not the text).

Drop folder for the Grok app's Obsidian connector (~/GrokBotContext/inbox/):
- The connector can write anywhere in ~/GrokBotContext, but publish.py rewrites memories/ on every
  run, so Grok should save new notes only in inbox/. Each .md or .txt note there (subfolders too,
  hidden files skipped) goes through the same checks as save_memory (length, category,
  credentials, rate limit) and joins the queue as a save by `obsidian-connector`.
- Optional frontmatter `title`, `project` and `category` are kept; otherwise a leading `# heading`
  or the file name is the title. An unknown category is dropped, not refused.
- A note changed in the last minute is left for the next run, in case Grok is still writing it.
- An accepted note is removed from inbox/. A refused one (too long, empty, looks like a
  credential) is moved to state/obsidian_refused/, out of Grok's reach. A rate-limited one stays
  for the next run.

Standard library only.
"""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
import time

import extract
import flag
import ingest
import mcp_gateway

INBOX = "_inbox"
INDEX = "mcp_saves_index.json"
LOG = "mcp_saves.jsonl"
DROP_DIR = mcp_gateway.PUBLISH_DIR / "inbox"
DROP_TOKEN = "obsidian-connector"
REFUSED = "obsidian_refused"
SETTLE_SECONDS = 60
RETRY_ERRORS = ("Too many saves", "review queue is full")


def fingerprint(text):
    return ingest.sha(re.sub(r"\s+", " ", text).strip().casefold())


def note_id(key):
    return f"mem-mcp-{key[:16]}"


def find_note(vault, memory_id):
    """Find a memory note by ID anywhere under 03-Memories (you may move it after review)."""
    for path in (vault / "03-Memories").rglob(f"{memory_id}.md"):
        return path
    for path in (vault / "03-Memories").rglob("*.md"):
        lines, _ = ingest.split_note(path.read_text(encoding="utf-8"))
        if lines and f"id: {memory_id}" in lines:
            return path
    return None


def render(entry, key, rules):
    title = entry.get("title") or re.sub(r"\s+", " ", entry["text"])[:80].rstrip(" .")
    created = entry["saved_at"][:10]
    lines = [f"id: {note_id(key)}", "type: memory", f"title: {ingest.scalar(title)}",
             f"category: {entry.get('category') or 'personal_context'}", "attribution: mcp_saved",
             "origin: mcp_save", "status: active", f"project: {ingest.scalar(entry.get('project') or '')}",
             "topics: []", "flags: []", "source: mcp_save",
             f"saved_by: {ingest.scalar(entry['token'])}", f"saved_at: {json.dumps([entry['saved_at']])}",
             f"created: {created}", "sensitivity: private", "access: private"]
    via = ("Written to ~/GrokBotContext/inbox by the Obsidian connector" if entry["token"] == DROP_TOKEN
           else f"Saved through MCP save_memory by the `{entry['token']}` connection")
    body = f"\n{entry['text']}\n\n## Evidence\n{via} on {entry['saved_at']}. Not reviewed yet.\n"
    text, _ = flag.flag_note(ingest.join_note(lines, body), rules)
    return text


def add_saved_at(text, entry):
    lines, body = ingest.split_note(text)
    times = json.loads(next((l.split(": ", 1)[1] for l in lines if l.startswith("saved_at: ")), "[]"))
    if entry["saved_at"] in times:
        return text
    lines = ingest.set_keys(lines, {"saved_at": json.dumps(sorted(times + [entry["saved_at"]]))})
    return ingest.join_note(lines, body)


def read_drop(path):
    """Return save_memory arguments for a note the Obsidian connector wrote."""
    lines, body = ingest.split_note(path.read_text(encoding="utf-8"))
    args = {}
    for line in lines or []:
        match = re.match(r"(title|project|category):\s*(.*)$", line)
        if match and match.group(2).strip().strip("\"'"):
            args[match.group(1)] = match.group(2).strip().strip("\"'")
    body = body.strip()
    heading = re.match(r"#\s+(.+)(\n+|$)", body)
    if heading:
        args.setdefault("title", heading.group(1).strip())
        body = body[heading.end():].strip()
    if "title" not in args and not path.stem.lower().startswith("untitled"):
        args["title"] = path.stem
    if args.get("category") not in extract.CATEGORIES:
        args.pop("category", None)
    args["text"] = body
    return args


def collect_drops(drop_dir, queue_dir, state_dir, rules, dry_run=False, now=None):
    """Move notes from the connector's drop folder into the save queue. Return (counts, log)."""
    counts, log = {}, []
    if not drop_dir.is_dir():
        if not dry_run and drop_dir.parent.is_dir():
            drop_dir.mkdir(mode=0o700)
        return counts, log
    now = now if now is not None else time.time()
    queue = mcp_gateway.SaveQueue(queue_dir, rules)
    files = sorted(p for p in drop_dir.rglob("*") if p.is_file() and p.suffix.lower() in (".md", ".txt")
                   and not any(part.startswith(".") for part in p.relative_to(drop_dir).parts))
    for path in files:
        details = {}
        if now - path.stat().st_mtime < SETTLE_SECONDS:
            outcome = "obsidian: changed in the last minute (next run)"
        elif dry_run:
            outcome = "obsidian: would be queued"
        else:
            try:
                args = read_drop(path)
            except (OSError, UnicodeDecodeError) as error:
                payload, is_error = {"error": f"unreadable ({type(error).__name__})"}, True
            else:
                payload, is_error, details = queue.save(DROP_TOKEN, "obsidian", args, clock=lambda: now)
            if not is_error:
                outcome = "obsidian: queued"
                path.unlink()
            elif any(text in payload["error"] for text in RETRY_ERRORS):
                outcome = "obsidian: rate limited (next run)"
            else:
                outcome = f"obsidian: refused ({payload['error']})"
                refused = state_dir / REFUSED
                refused.mkdir(parents=True, exist_ok=True)
                refused.chmod(0o700)
                path.rename(refused / f"{int(now)}-{path.name}")
        counts[outcome] = counts.get(outcome, 0) + 1
        log.append({"at": ingest.iso(datetime.now(timezone.utc)), "file": str(path.relative_to(drop_dir)),
                    "outcome": outcome, "text_sha256": details.get("text_sha256"), "memory_id": None})
    return counts, log


def run(vault, queue_dir=mcp_gateway.QUEUE_DIR, state_dir=ingest.STATE_DIR, rules=None, dry_run=False,
        drop_dir=DROP_DIR):
    rules = rules if rules is not None else flag.load_rules()
    counts, log = collect_drops(drop_dir, queue_dir, state_dir, rules, dry_run) if drop_dir else ({}, [])
    files = sorted(queue_dir.glob("*.json")) if queue_dir.is_dir() else []
    index_path = state_dir / INDEX
    index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {}
    folder = vault / "03-Memories" / INBOX
    for path in files:
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(entry.get("text"), str) or not entry["text"].strip():
                raise ValueError("no text")
        except (ValueError, OSError) as error:
            outcome, key, memory_id = f"unreadable ({error})", None, None
        else:
            key = fingerprint(entry["text"])
            memory_id = note_id(key)
            existing = find_note(vault, memory_id)
            if existing:
                updated = add_saved_at(existing.read_text(encoding="utf-8"), entry)
                outcome = "saved again (added to existing note)"
                if not dry_run and updated != existing.read_text(encoding="utf-8"):
                    ingest.write_atomic(existing, updated)
            elif key in index:
                outcome = "deleted by you (not recreated)"
            else:
                outcome = "filed for review"
                if not dry_run:
                    folder.mkdir(parents=True, exist_ok=True)
                    ingest.write_atomic(folder / f"{memory_id}.md", render(entry, key, rules))
                    index[key] = {"id": memory_id, "first_saved": entry["saved_at"]}
        counts[outcome] = counts.get(outcome, 0) + 1
        log.append({"at": ingest.iso(datetime.now(timezone.utc)), "file": path.name, "outcome": outcome,
                    "text_sha256": key, "memory_id": memory_id})
        if not dry_run and not outcome.startswith("unreadable"):
            path.unlink()
    if not dry_run and log:
        state_dir.mkdir(parents=True, exist_ok=True)
        ingest.write_atomic(index_path, json.dumps(index, indent=1, sort_keys=True) + "\n")
        with (state_dir / LOG).open("a", encoding="utf-8") as file:
            file.writelines(json.dumps(item) + "\n" for item in log)
    prefix = "[dry run] " if dry_run else ""
    for outcome, count in sorted(counts.items()):
        print(f"{prefix}saves: {count} {outcome}")
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--vault", type=Path, default=Path.home() / "personal_chats")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run(args.vault, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
