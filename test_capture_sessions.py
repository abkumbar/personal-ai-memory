import json
import os
from pathlib import Path
import tempfile
import time
import unittest

import capture_sessions
import extract
import ingest

OLD = time.time() - 3600  # An hour ago: idle.


def cc(kind, uuid, content, **extra):
    record = {"type": kind, "uuid": uuid, "timestamp": f"2026-11-01T10:00:{uuid[-2:]}Z",
              "cwd": "/Users/me/proj", "sessionId": "sess-1",
              "message": {"role": kind, "content": content, "model": "claude-x"}}
    record.update(extra)
    return record


def claude_code_records():
    return [
        {"type": "custom-title", "customTitle": "Build the sleep tracker", "sessionId": "sess-1"},
        cc("user", "u-01", "I want SwiftUI and HealthKit for the sleep tracker.\n"
                           "<system-reminder>INJECTED REMINDER</system-reminder>"),
        cc("assistant", "a-02", [{"type": "thinking", "thinking": "SECRET THINKING"},
                                 {"type": "text", "text": "Good choice, SwiftUI fits."},
                                 {"type": "tool_use", "name": "Bash", "input": {"command": "TOOL CMD"}}]),
        cc("user", "u-03", [{"type": "tool_result", "content": "TOOL OUTPUT"}]),
        cc("user", "u-04", "<bash-input>ls SHELL INPUT</bash-input>"),
        cc("user", "u-05", "Sidechain words", isSidechain=True),
        cc("user", "u-06", "Meta words", isMeta=True),
        cc("user", "u-07", '<pasted_content id="x1">pasted plan text</pasted_content>'),
        {"type": "queue-operation", "operation": "enqueue"},
    ]


def codex_item(turn, item_id, kind, text, phase=None, when="2026-11-02T09:00:00Z"):
    item = {"type": kind, "id": item_id, "content": [{"type": "text" if kind == "UserMessage" else "Text",
                                                      "text": text}]}
    if phase:
        item["phase"] = phase
    return {"timestamp": when, "type": "event_msg",
            "payload": {"type": "item_completed", "turn_id": turn, "item": item}}


def codex_records(thread="th-1", parent=None):
    return [
        {"type": "session_meta", "payload": {"id": thread, "cwd": "/Users/me/oura",
                                             "parent_thread_id": parent,
                                             "creator_account_id": "ACCOUNT-SECRET"}},
        {"type": "response_item", "payload": {"type": "message", "role": "developer",
                                              "content": [{"type": "input_text", "text": "DEVELOPER PROMPT"}]}},
        codex_item("t1", "item-1", "UserMessage",
                   "# Context from my IDE setup:\n\n## Open tabs:\n- IDE SECRET\n\n"
                   "## My request for Codex:\nPull my Oura data into SQLite."),
        codex_item("t1", "item-2", "AgentMessage", "Looking at the API now. COMMENTARY", phase="commentary"),
        codex_item("t1", "item-3", "AgentMessage", "Built oura_sync.py using SQLite.", phase="final_answer"),
        codex_item("t2", "item-1", "UserMessage", "<heartbeat><instructions>AUTOMATION</instructions></heartbeat>"),
        codex_item("t2", "item-2", "AgentMessage", "Day 1 lesson AUTOMATED REPLY", phase="final_answer"),
    ]


def write_jsonl(path, records, mtime=OLD):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))


class CaptureTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.vault = self.root / "vault"
        (self.vault / "02-Conversations").mkdir(parents=True)
        self.state = self.root / "state"
        self.claude_root = self.root / "claude" / "projects"
        self.codex_root = self.root / "codex"
        self.cc_file = self.claude_root / "-Users-me-proj" / "sess-1.jsonl"
        write_jsonl(self.cc_file, claude_code_records())
        (self.codex_root / "session_index.jsonl").parent.mkdir(parents=True)
        (self.codex_root / "session_index.jsonl").write_text(
            json.dumps({"id": "th-1", "thread_name": "Oura sync"}) + "\n", encoding="utf-8")
        self.codex_file = self.codex_root / "sessions" / "2026" / "11" / "02" / "rollout-a.jsonl"
        write_jsonl(self.codex_file, codex_records())
        write_jsonl(self.codex_root / "sessions" / "2026" / "11" / "02" / "rollout-b.jsonl",
                    codex_records("th-2", parent="th-1"))

    def capture(self, **kwargs):
        return capture_sessions.run(self.vault, self.claude_root, self.codex_root,
                                    state_dir=self.state, **kwargs)

    def note(self, source):
        notes = list((self.vault / "02-Conversations").glob(f"{source}-*.md"))
        self.assertEqual(len(notes), 1)
        return notes[0].read_text(encoding="utf-8")

    def test_claude_code_keeps_only_typed_text_and_replies(self):
        self.capture()
        text = self.note("claude_code")
        for expected in ("source: claude_code", "access: private", 'title: "Build the sleep tracker"',
                         "I want SwiftUI and HealthKit", "Good choice, SwiftUI fits.", "pasted plan text"):
            self.assertIn(expected, text)
        for hidden in ("INJECTED REMINDER", "SECRET THINKING", "TOOL CMD", "TOOL OUTPUT",
                       "SHELL INPUT", "Sidechain words", "Meta words", "pasted_content"):
            self.assertNotIn(hidden, text)

    def test_codex_keeps_request_and_final_answers_only(self):
        self.capture()
        text = self.note("codex")  # Exactly one: the reviewer thread with a parent is skipped.
        for expected in ("source: codex", 'title: "Oura sync"', "Pull my Oura data into SQLite.",
                         "Built oura_sync.py using SQLite."):
            self.assertIn(expected, text)
        for hidden in ("DEVELOPER PROMPT", "IDE SECRET", "COMMENTARY", "AUTOMATION", "AUTOMATED REPLY",
                       "ACCOUNT-SECRET"):
            self.assertNotIn(hidden, text)

    def test_active_session_waits(self):
        os.utime(self.cc_file, None)  # Just modified.
        self.capture()
        self.assertEqual(list((self.vault / "02-Conversations").glob("claude_code-*.md")), [])

    def test_rerun_is_unchanged_and_survives_cleanup_of_original(self):
        self.capture()
        before = self.note("claude_code")
        self.cc_file.unlink()  # Claude Code cleans up old transcripts.
        counts = self.capture()
        self.assertEqual(counts["codex", "unchanged"], 1)
        self.assertEqual(counts["claude_code", "unchanged"], 1)
        self.assertEqual(before, self.note("claude_code"))

    def test_grown_session_updates_note_and_extracts_incrementally(self):
        self.capture()

        class Model:
            def __init__(self):
                self.calls = []

            def __call__(self, system, user):
                self.calls.append(user)
                return {"memories": []}

        extract.run(self.vault, Model(), "fake", state_dir=self.state)
        records = claude_code_records() + [cc("user", "u-08", "Also log caffeine intake daily.")]
        write_jsonl(self.cc_file, records)
        counts = self.capture()
        self.assertEqual(counts["claude_code", "updated"], 1)
        model = Model()
        stats = extract.run(self.vault, model, "fake", state_dir=self.state)
        self.assertEqual(stats["conversations processed (incremental)"], 1)
        self.assertIn("Also log caffeine intake daily.", model.calls[0])
        self.assertNotIn("I want SwiftUI", model.calls[0])

    def test_dry_run_writes_nothing(self):
        self.capture(dry_run=True)
        self.assertEqual(list((self.vault / "02-Conversations").iterdir()), [])
        self.assertFalse((self.vault / "01-Raw-Exports").exists())
        self.assertFalse(self.state.exists())

    def test_snapshots_are_private_files_in_the_vault(self):
        self.capture()
        snapshots = list((self.vault / "01-Raw-Exports" / "claude_code").glob("*.json"))
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(extract.latest_exports(self.vault),
                         [("claude_code", self.vault / "01-Raw-Exports" / "claude_code"),
                          ("codex", self.vault / "01-Raw-Exports" / "codex")])


if __name__ == "__main__":
    unittest.main()
