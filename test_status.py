import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import capture_sessions
import extract
import ingest
import status
import test_capture_sessions as fixtures
from test_sync import GROK


class NoMemories:
    def __call__(self, system, user):
        return {"memories": []}


class StatusTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.vault = self.root / "vault"
        (self.vault / "02-Conversations").mkdir(parents=True)
        (self.vault / "03-Memories").mkdir()
        self.state = self.root / "state"
        patch = mock.patch.object(ingest, "STATE_DIR", self.state)
        patch.start()
        self.addCleanup(patch.stop)

    def grok_export(self, data=GROK, name="prod-grok-backend.json"):
        path = self.root / "in" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(data))
        return path

    def import_grok(self):
        ingest.run([("grok", self.grok_export())], self.vault, state_dir=self.state)

    def sessions(self):
        claude_root, codex_root = self.root / "claude", self.root / "codex"
        cc_file = claude_root / "-Users-me-proj" / "sess-1.jsonl"
        fixtures.write_jsonl(cc_file, fixtures.claude_code_records())
        fixtures.write_jsonl(codex_root / "sessions" / "rollout-a.jsonl", fixtures.codex_records())
        capture_sessions.run(self.vault, claude_root, codex_root, state_dir=self.state)
        return cc_file, claude_root, codex_root

    def row(self, source, now=None):
        rows = status.provider_status(self.vault, now=now) + status.session_status(self.vault, now=now)
        return next(r for r in rows if r["source"] == source)

    def test_export_age_nudges_after_7_days_and_warns_after_30(self):
        self.import_grok()
        archived = datetime.now(timezone.utc)
        for days, expected in ((5, None), (8, "Nudge: export is 8 days old"), (31, "Warning: export is 31 days old")):
            warnings = self.row("grok", now=archived + timedelta(days=days))["warnings"]
            age = [w for w in warnings if "days old" in w]
            self.assertEqual(age[0].split(".")[0] if age else None, expected)

    def test_backlog_splits_new_grown_and_changed(self):
        cc_file, claude_root, codex_root = self.sessions()
        self.assertEqual(self.row("claude_code")["backlog"],
                         {"new": 1, "grown": 0, "changed": 0, "messages_behind": 3, "total": 1})
        extract.run(self.vault, NoMemories(), "fake", state_dir=self.state)
        self.assertEqual(self.row("claude_code")["backlog"]["total"], 0)
        fixtures.write_jsonl(cc_file, fixtures.claude_code_records()
                             + [fixtures.cc("user", "u-08", "One more."), fixtures.cc("assistant", "a-09", "Noted.")])
        capture_sessions.run(self.vault, claude_root, codex_root, state_dir=self.state)
        row = self.row("claude_code")
        self.assertEqual(row["backlog"], {"new": 0, "grown": 1, "changed": 0, "messages_behind": 2, "total": 1})
        self.assertIn("Extraction backlog: 1 grown (2 messages). Run sync.py.", row["warnings"])

        self.import_grok()
        extract.run(self.vault, NoMemories(), "fake", state_dir=self.state)
        edited = json.loads(json.dumps(GROK))
        edited["conversations"][0]["responses"][0]["response"]["message"] = "edited"
        ingest.run([("grok", self.grok_export(edited, "edited.json"))], self.vault, state_dir=self.state)
        self.assertEqual(self.row("grok")["backlog"]["changed"], 1)

    def test_deleted_notes_are_counted(self):
        self.import_grok()
        self.assertEqual(self.row("grok")["deleted"], 0)
        next((self.vault / "02-Conversations").glob("grok-*.md")).unlink()
        self.assertEqual(self.row("grok")["deleted"], 1)

    def test_session_rows_show_last_scan(self):
        self.sessions()
        row = self.row("codex")
        self.assertEqual(row["conversations"], 1)
        self.assertEqual(row["scan"], {"read": 1})
        self.assertEqual(row["scan_age_minutes"], 0)
        self.assertFalse([w for w in row["warnings"] if "scan" in w.casefold()])
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        self.assertTrue(any("Is the job running?" in w for w in self.row("codex", now=later)["warnings"]))

    def test_no_scan_and_failed_scan_are_reported(self):
        self.assertIn("No session scan recorded", self.row("codex")["warnings"][0])
        with mock.patch.object(capture_sessions, "scan", side_effect=SystemExit("zstd missing")):
            with self.assertRaises(SystemExit):
                capture_sessions.run(self.vault, state_dir=self.state)
        self.assertEqual(self.row("codex")["warnings"][0], "Last scan failed: SystemExit: zstd missing")

    def test_dry_run_records_no_scan(self):
        claude_root = self.root / "claude"
        fixtures.write_jsonl(claude_root / "p" / "s.jsonl", fixtures.claude_code_records())
        capture_sessions.run(self.vault, claude_root, self.root / "codex", state_dir=self.state, dry_run=True)
        self.assertFalse((self.state / capture_sessions.LAST_SCAN).exists())

    def test_render_has_exports_and_sessions_tables(self):
        self.import_grok()
        self.sessions()
        report = status.render(status.provider_status(self.vault), sessions=status.session_status(self.vault))
        self.assertIn("## Local sessions", report)
        self.assertIn("| Claude Code | 1 |", report)
        self.assertIn("### Codex", report)
        self.assertIn("| grok | 1 |", report)


if __name__ == "__main__":
    unittest.main()
