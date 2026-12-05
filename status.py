#!/usr/bin/env python3
"""Per-source sync status: what is captured, how fresh it is, and where the gaps are.

Covers the official exports (ChatGPT, Claude, Grok) and the local sessions that
capture_sessions.py picks up (Claude Code, Codex). For each source: export age (nudge after
7 days, warn after 30), when the session scan last ran, the extraction backlog (new, grown and
changed conversations), and conversations you deleted from the vault, which stay deleted.

  python3 status.py           print the report and write 05-Reports/Sync Status.md

Standard library only. Reads the vault, the archived exports and pipeline state.
"""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import capture_sessions
import extract
import ingest
import policy

PROVIDERS = ("chatgpt", "claude", "grok")  # Export sources; sync.py looks for these in Downloads.
SESSION_LABELS = {"claude_code": "Claude Code", "codex": "Codex"}
NUDGE_DAYS = 7
STALE_DAYS = 30
SCAN_STALE_MINUTES = 60  # The capture job runs every 15 minutes.
PULL_STALE_DAYS = 3  # Pulls run only while ChatGPT or Claude is open in the browser.
QUIET_GAP_DAYS = 45
UNIMPORTED = {
    "claude": "Claude exports also contain saved memories and projects (not imported).",
    "grok": "Grok exports also contain projects and tasks (not imported). Conversations from the "
            "Grok Bot desktop/iPhone app may not be included in the grok.com export.",
    "chatgpt": "ChatGPT exports also contain saved memories and custom instructions (not imported).",
}
CAPTURE = {
    "chatgpt": "Settings > Data controls > Export data (emailed link)",
    "claude": "Settings > Privacy > Export data (emailed link)",
    "grok": "grok.com > Settings > Data controls > Export (or accounts.x.ai)",
}


def days_between(a, b):
    return (b - a).days if a and b else None


def backlog(conversations, extracted):
    """Conversations waiting for extraction: new, grown (with messages behind) or changed."""
    result = {"new": 0, "grown": 0, "changed": 0, "messages_behind": 0}
    for conversation in conversations:
        previous = extracted.get(conversation["key"])
        mode = extract.plan(conversation, previous)
        if mode == "skip":
            continue
        if previous is None:
            result["new"] += 1
            result["messages_behind"] += len(conversation["messages"])
        elif mode == "incremental":
            result["grown"] += 1
            result["messages_behind"] += len(conversation["messages"]) - previous["watermark"]
        else:
            result["changed"] += 1
            result["messages_behind"] += len(conversation["messages"])
    result["total"] = result["new"] + result["grown"] + result["changed"]
    return result


def backlog_text(b):
    if not b["total"]:
        return "none"
    parts = [f"{b[k]} {k}" for k in ("new", "grown", "changed") if b[k]]
    return f"{', '.join(parts)} ({b['messages_behind']} messages)"


def pull_status(source, manifest, newest_export, now):
    """What the browser pull did for one source, and how its copies compared with exports."""
    path = ingest.STATE_DIR / ingest.PULL_STATE
    info = (json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}).get(source)
    if not info:
        return None
    entries = [e for e in manifest.values() if e.get("source") == source]
    provisional = [e for e in entries if e.get("fidelity") == "provisional"]
    unconfirmed = [e for e in provisional if newest_export and ingest.parse_time(e.get("updated_at"))
                   and ingest.parse_time(e["updated_at"]) <= newest_export]
    last = ingest.parse_time(info.get("last_pull"))
    return {"first_pull": info.get("first_pull"), "last_pull": info.get("last_pull") or "-",
            "pull_age_days": days_between(last, now), "error": info.get("error"),
            "provisional": len(provisional), "unconfirmed": len(unconfirmed),
            "checks": dict(Counter(e["pull_check"] for e in entries if e.get("pull_check"))),
            "missed": sum(1 for e in entries if e.get("missed_by_pull"))}


def pull_warnings(pull):
    warnings = []
    if pull["error"]:
        warnings.append(f"Last browser pull failed: {pull['error']}")
    if pull["pull_age_days"] is not None and pull["pull_age_days"] > PULL_STALE_DAYS:
        warnings.append(f"No browser pull in {pull['pull_age_days']} days. Pulls run while the site is open "
                        "in the browser with the Memory Vault Pull extension.")
    if pull["checks"].get("mismatch"):
        warnings.append(f"{pull['checks']['mismatch']} pulled conversation(s) differed from the export of the "
                        "same version: the pull reader needs a look (manifest entries with pull_check: mismatch).")
    if pull["missed"]:
        warnings.append(f"{pull['missed']} conversation(s) arrived only with the export; the pull missed them.")
    if pull["unconfirmed"]:
        warnings.append(f"{pull['unconfirmed']} pulled conversation(s) are not in the latest export: deleted in "
                        "the app, or a pull bug.")
    return warnings


def pull_line(pull):
    checks = ", ".join(f"{n} {k}" for k, n in sorted(pull["checks"].items())) or "none yet"
    return (f"Browser pull: last {pull['last_pull'][:16].replace('T', ' ')}, {pull['provisional']} provisional "
            f"(waiting for an export to confirm), checks against exports: {checks}")


def deleted_counts(vault):
    """Manifest entries whose note is gone from the vault. ingest.py never recreates them."""
    manifest = ingest.load_manifest(ingest.STATE_DIR / "manifest.json")
    present = ingest.index_notes(vault / "02-Conversations") if (vault / "02-Conversations").is_dir() else {}
    return Counter(entry.get("source") for key, entry in manifest.items() if key not in present)


def memory_counts(vault):
    """Counter of (source, "total" | access value | "published") over memory notes."""
    memories = Counter()
    for _, text in policy.memory_notes(vault):
        lines, _ = ingest.split_note(text)
        source = policy.value(lines, "source")
        memories[(source, "total")] += 1
        memories[(source, policy.value(lines, "access"))] += 1
        if policy.value(lines, "publish_status") == "published":
            memories[(source, "published")] += 1
    return memories


def last_scan(now):
    path = ingest.STATE_DIR / capture_sessions.LAST_SCAN
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    finished = ingest.parse_time(data.get("finished"))
    data["age_minutes"] = int((now - finished).total_seconds() // 60) if finished else None
    return data


def provider_status(vault, now=None):
    now = now or datetime.now(timezone.utc)
    extracted = extract.load_state(ingest.STATE_DIR / "extraction.json")
    try:
        exports = dict(extract.latest_exports(vault))
    except SystemExit:  # Nothing imported yet: every source reports "No export imported yet."
        exports = {}
    deleted = deleted_counts(vault)
    memories = memory_counts(vault)
    manifest = ingest.load_manifest(ingest.STATE_DIR / "manifest.json")
    current = extract.current_conversations(vault) if exports or any(
        ingest.pull_folder(vault, s).is_dir() for s in ingest.PULL_SOURCES) else []
    rows = []
    for source in PROVIDERS:
        row = {"source": source, "warnings": []}
        path = exports.get(source)
        if path is None:
            row["warnings"].append("No export imported yet.")
            pull = pull_status(source, manifest, None, now)
            if pull:
                row["pull"] = pull
                row["warnings"] += pull_warnings(pull)
            rows.append(row)
            continue
        conversations = ingest.read_export(source, path)
        created = sorted(c["created"] for c in conversations if c["created"])
        newest = max((c["updated"] or c["created"] for c in conversations if c["updated"] or c["created"]), default=None)
        newest_conv = max(conversations, key=lambda c: c["updated"] or c["created"] or ingest.EPOCH, default=None)
        archived = datetime.strptime(path.name[:8], "%Y%m%d").replace(tzinfo=timezone.utc)
        waiting = backlog([c for c in current if c["source"] == source], extracted)
        gaps = [(a, b) for a, b in zip(created, created[1:]) if days_between(a, b) > QUIET_GAP_DAYS]
        row.update({
            "archive": path.name, "archived": archived.date().isoformat(),
            "conversations": len(conversations),
            "first": created[0].date().isoformat() if created else "-",
            "newest_activity": ingest.iso(newest) if newest else "-",
            "newest_title": newest_conv["title"] if newest_conv else "-",
            "export_age_days": days_between(archived, now),
            "silent_before_export_days": days_between(newest, archived) if newest else None,
            "pending_extraction": waiting["total"], "backlog": waiting,
            "deleted": deleted[source],
            "memories": memories[(source, "total")], "approved": memories[(source, "approved")],
            "published": memories[(source, "published")],
            "quiet_periods": [f"{a.date()} to {b.date()} ({days_between(a, b)} days)" for a, b in gaps],
        })
        age = row["export_age_days"]
        if age is not None and age > STALE_DAYS:
            row["warnings"].append(f"Warning: export is {age} days old. Request a new one: {CAPTURE[source]}.")
        elif age is not None and age > NUDGE_DAYS:
            row["warnings"].append(f"Nudge: export is {age} days old. Time for a new one: {CAPTURE[source]}.")
        if row["silent_before_export_days"] and row["silent_before_export_days"] > STALE_DAYS:
            row["warnings"].append(f"No activity in the {row['silent_before_export_days']} days before the export. "
                                   "Either unused, or this export misses where you chat now.")
        if waiting["total"]:
            row["warnings"].append(f"Extraction backlog: {backlog_text(waiting)}. Run sync.py.")
        pull = pull_status(source, manifest, newest, now)
        if pull:
            row["pull"] = pull
            row["warnings"] += pull_warnings(pull)
        row["warnings"].append(UNIMPORTED[source])
        rows.append(row)
    return rows


def session_status(vault, now=None):
    """One row per local session source (Claude Code, Codex)."""
    now = now or datetime.now(timezone.utc)
    extracted = extract.load_state(ingest.STATE_DIR / "extraction.json")
    deleted = deleted_counts(vault)
    scan = last_scan(now)
    memories = memory_counts(vault)
    rows = []
    for source in ingest.SESSION_SOURCES:
        folder = vault / "01-Raw-Exports" / source
        conversations = ingest.read_export(source, folder) if folder.is_dir() else []
        newest = max((c["updated"] or c["created"] for c in conversations if c["updated"] or c["created"]),
                     default=None)
        newest_conv = max(conversations, key=lambda c: c["updated"] or c["created"] or ingest.EPOCH, default=None)
        waiting = backlog(conversations, extracted)
        prefix = f"{source}: "
        scanned = {k[len(prefix):]: v for k, v in ((scan or {}).get("scan") or {}).items() if k.startswith(prefix)}
        row = {"source": source, "label": SESSION_LABELS[source], "conversations": len(conversations),
               "newest_activity": ingest.iso(newest) if newest else "-",
               "newest_title": newest_conv["title"] if newest_conv else None,
               "last_scan": scan["finished"] if scan else "-",
               "scan_age_minutes": scan["age_minutes"] if scan else None,
               "scan": scanned, "pending_extraction": waiting["total"], "backlog": waiting,
               "deleted": deleted[source], "memories": memories[(source, "total")],
               "approved": memories[(source, "approved")], "published": memories[(source, "published")],
               "warnings": []}
        if scan is None:
            row["warnings"].append("No session scan recorded. Run capture_sessions.py or load the launchd job.")
        elif scan.get("error"):
            row["warnings"].append(f"Last scan failed: {scan['error']}")
        elif row["scan_age_minutes"] is not None and row["scan_age_minutes"] > SCAN_STALE_MINUTES:
            row["warnings"].append(f"Last scan was {row['scan_age_minutes']} minutes ago. Is the job running? "
                                   "Check: launchctl print gui/$(id -u)/com.personalmemory.capture")
        if scanned.get("still active"):
            row["warnings"].append(f"{scanned['still active']} session(s) still active; captured after "
                                   "30 minutes idle.")
        if waiting["total"]:
            row["warnings"].append(f"Extraction backlog: {backlog_text(waiting)}. Run sync.py.")
        rows.append(row)
    return rows


def render(rows, now=None, sessions=None):
    now = now or datetime.now(timezone.utc)
    out = ["# Sync Status", "", f"Generated {ingest.iso(now)} by status.py; rerunning overwrites this note.", "",
           "## Exports", "",
           "| Provider | Conversations | First | Newest activity | Export archived | Age (days) | "
           "Pending extraction | Memories | Approved | Published | Deleted |",
           "|---|---:|---|---|---|---:|---:|---:|---:|---:|---:|"]
    for r in rows:
        if "conversations" not in r:
            out.append(f"| {r['source']} | 0 | - | - | - | - | - | - | - | - | - |")
            continue
        out.append(f"| {r['source']} | {r['conversations']} | {r['first']} | {r['newest_activity'][:10]} | "
                   f"{r['archived']} | {r['export_age_days']} | {r['pending_extraction']} | {r['memories']} | "
                   f"{r['approved']} | {r['published']} | {r.get('deleted', 0)} |")
    if sessions:
        out += ["", "## Local sessions", "",
                "| Source | Sessions | Newest activity | Last scan | Pending extraction | Memories | Approved | "
                "Published | Deleted |",
                "|---|---:|---|---|---:|---:|---:|---:|---:|"]
        for r in sessions:
            scan = r["last_scan"][:16].replace("T", " ") if r["last_scan"] != "-" else "-"
            out.append(f"| {r['label']} | {r['conversations']} | {r['newest_activity'][:10]} | {scan} | "
                       f"{r['pending_extraction']} | {r['memories']} | {r['approved']} | {r['published']} | "
                       f"{r['deleted']} |")
    out += ["", "Deleted: conversations removed from the vault. They stay deleted; re-imports skip them.",
            "", "## Gaps and actions", ""]
    for r in rows:
        out.append(f"### {r['source']}")
        if r.get("newest_title"):
            out.append(f"- Last captured conversation: {policy.cell(r['newest_title'])} ({r['newest_activity']})")
        if r.get("pull"):
            out.append(f"- {pull_line(r['pull'])}")
        out += [f"- {w}" for w in r["warnings"]]
        if r.get("quiet_periods"):
            out.append(f"- Quiet periods over {QUIET_GAP_DAYS} days: " + "; ".join(r["quiet_periods"]))
        out.append(f"- How to export: {CAPTURE[r['source']]}")
        out.append("")
    for r in sessions or []:
        out.append(f"### {r['label']}")
        if r.get("newest_title"):
            out.append(f"- Last captured session: {policy.cell(r['newest_title'])} ({r['newest_activity']})")
        if r["scan"]:
            out.append("- Last scan: " + ", ".join(f"{v} {k}" for k, v in sorted(r["scan"].items())))
        out += [f"- {w}" for w in r["warnings"]]
        out.append("")
    return "\n".join(out) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--vault", type=Path, default=Path.home() / "personal_chats")
    args = parser.parse_args()
    rows = provider_status(args.vault)
    report = render(rows, sessions=session_status(args.vault))
    policy.write_report(args.vault, "Sync Status.md", report)
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
