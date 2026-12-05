import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

import flag
import inbox
import ingest
import mcp_gateway as G
import policy
import publish

RULES = flag.load_rules()
APPROVE_ALL = {"version": 1, "never_auto_approve_flags": ["credentials"],
               "auto_approve_attribution": ["user_stated", "mcp_saved"], "default": "approve",
               "project_aliases": {}, "rules": [{"id": "everything", "action": "approve"}]}


class SaveTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.vault = self.root / "vault"
        (self.vault / "03-Memories").mkdir(parents=True)
        (self.vault / "02-Conversations").mkdir()
        self.publish_dir = self.root / "GrokBotContext"
        self.publish_dir.mkdir()
        self.queue = self.root / "state" / "mcp_inbox"
        self.drops = self.publish_dir / "inbox"
        self.state = self.root / "state"
        self.log = self.state / "access.jsonl"
        self.tokens = G.Tokens(self.state / "tokens.json")
        self.reader = self.tokens.create("grok-bot")
        self.writer = self.tokens.create("claude-save", ["write"])
        self.both = self.tokens.create("chatgpt-app", ["read", "write"])
        self.server = G.make_server("127.0.0.1", 0, self.publish_dir, self.tokens, self.log,
                                    vault=self.vault, queue_dir=self.queue, keyword_rules=RULES)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/mcp"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def rpc(self, token, method, params=None):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
        request = urllib.request.Request(self.url, body, method="POST", headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read())["result"]

    def save(self, token=None, **args):
        result = self.rpc(token or self.writer, "tools/call", {"name": "save_memory", "arguments": args})
        return result["isError"], result["structuredContent"]

    def tools(self, token):
        return [t["name"] for t in self.rpc(token, "tools/list")["tools"]]

    def queued(self):
        return sorted(self.queue.glob("*.json")) if self.queue.exists() else []

    def file(self):
        with mock.patch("sys.stdout"):
            return inbox.run(self.vault, self.queue, self.state, RULES, drop_dir=self.drops)

    def inbox_notes(self):
        return sorted((self.vault / "03-Memories" / "_inbox").glob("*.md"))

    # --- Scopes -------------------------------------------------------------

    def test_each_token_sees_only_its_scope(self):
        self.assertEqual(self.tools(self.reader), ["search_memory", "get_memory", "get_project_context"])
        self.assertEqual(self.tools(self.writer), ["save_memory"])
        self.assertEqual(self.tools(self.both), ["search_memory", "get_memory", "get_project_context", "save_memory"])
        self.assertIn("save_memory", self.rpc(self.writer, "initialize", {"protocolVersion": "2025-06-18"})["instructions"])

    def test_read_token_cannot_save(self):
        error, payload = self.save(self.reader, text="The user prefers Postgres.")
        self.assertTrue(error)
        self.assertEqual(payload["error"], "This connection is read-only.")
        self.assertEqual(self.queued(), [])

    def test_write_only_token_cannot_read(self):
        result = self.rpc(self.writer, "tools/call", {"name": "search_memory", "arguments": {"query": "x"}})
        self.assertTrue(result["isError"])

    def test_tokens_from_before_scopes_are_read_only(self):
        data = self.tokens.load()
        legacy = "pmem_legacy-token"
        data["tokens"].append({"name": "old", "sha256": G.digest(legacy), "created": "2026-11-01T00:00:00Z",
                               "revoked": None})
        self.tokens.save(data)
        self.assertEqual(self.tools(legacy), ["search_memory", "get_memory", "get_project_context"])
        self.assertTrue(self.save(legacy, text="anything")[0])

    def test_unknown_scope_refused(self):
        with self.assertRaises(SystemExit):
            self.tokens.create("bad", ["admin"])

    # --- Saving ---------------------------------------------------------------

    def test_save_queues_privately_outside_the_vault(self):
        error, payload = self.save(text="The user wants the sleep app to log caffeine intake daily.",
                                   title="Caffeine logging", category="project_context", project="sleep-app")
        self.assertFalse(error)
        self.assertEqual(payload["status"], "pending_review")
        files = self.queued()
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(files[0].read_text())["token"], "claude-save")
        self.assertEqual(list((self.vault / "03-Memories").iterdir()), [])

    def test_bad_saves_are_refused(self):
        for args in ({"text": "   "}, {"text": "x" * (G.MAX_SAVE_TEXT + 1)}, {"text": "ok", "category": "secrets"},
                     {"text": "My GitHub token is ghp_abcdefghijklmnopqrstuvwxyz0123456789"},
                     {"text": "The wifi password is hunter2"}):
            self.assertTrue(self.save(**args)[0], args)
        self.assertEqual(self.queued(), [])

    def test_saves_are_rate_limited(self):
        for i in range(G.SAVES_PER_HOUR):
            self.assertFalse(self.save(text=f"Fact number {i}.")[0])
        error, payload = self.save(text="One too many.")
        self.assertTrue(error)
        self.assertIn("Too many saves", payload["error"])
        self.assertFalse(self.save(self.both, text="Another connection is not affected.")[0])

    def test_access_log_has_hash_not_text(self):
        self.save(text="The user is planning a trip to Hampi in March.")
        log = self.log.read_text()
        self.assertNotIn("Hampi", log)
        entry = [json.loads(l) for l in log.splitlines() if '"tool"' in l][-1]
        self.assertEqual((entry["tool"], entry["chars"]), ("save_memory", 46))
        self.assertEqual(len(entry["text_sha256"]), 64)

    def test_refuses_queue_inside_vault(self):
        with self.assertRaises(SystemExit):
            G.make_server("127.0.0.1", 0, self.publish_dir, self.tokens, self.log, vault=self.vault,
                          queue_dir=self.vault / "queue")

    # --- Filing into the vault ------------------------------------------------

    def test_filed_note_is_private_and_flagged(self):
        self.save(text="The user takes medication for seasonal allergies.", project="sleep-app")
        self.assertEqual(self.file(), {"filed for review": 1})
        self.assertEqual(self.queued(), [])
        text = self.inbox_notes()[0].read_text(encoding="utf-8")
        for expected in ("type: memory", "access: private", "origin: mcp_save", "attribution: mcp_saved",
                         'saved_by: "claude-save"', 'project: "sleep-app"', "The user takes medication"):
            self.assertIn(expected, text)
        self.assertIn("health", flag.read_list(ingest.split_note(text)[0], "flags")[0])

    def test_same_fact_twice_is_one_note(self):
        self.save(text="The user prefers dark mode.")
        self.file()
        self.save(self.both, text="the user  prefers DARK mode.")
        self.assertEqual(self.file(), {"saved again (added to existing note)": 1})
        notes = self.inbox_notes()
        self.assertEqual(len(notes), 1)
        lines, _ = ingest.split_note(notes[0].read_text(encoding="utf-8"))
        saved_at = json.loads(next(l for l in lines if l.startswith("saved_at: "))[len("saved_at: "):])
        self.assertEqual(len(saved_at), 2)

    def test_deleted_note_stays_deleted(self):
        self.save(text="The user is learning Rust.")
        self.file()
        self.inbox_notes()[0].unlink()
        self.save(self.both, text="The user is learning Rust.")
        self.assertEqual(self.file(), {"deleted by you (not recreated)": 1})
        self.assertEqual(self.inbox_notes(), [])

    def test_note_moved_out_of_inbox_is_still_found(self):
        self.save(text="The user runs on Tuesdays.")
        self.file()
        note = self.inbox_notes()[0]
        note.rename(self.vault / "03-Memories" / note.name)
        self.save(self.both, text="The user runs on Tuesdays.")
        self.assertEqual(self.file(), {"saved again (added to existing note)": 1})

    def test_dry_run_files_nothing(self):
        self.save(text="The user likes sourdough.")
        with mock.patch("sys.stdout"):
            inbox.run(self.vault, self.queue, self.state, RULES, dry_run=True, drop_dir=self.drops)
        self.assertEqual(len(self.queued()), 1)
        self.assertEqual(self.inbox_notes(), [])

    # --- Obsidian connector drop folder ----------------------------------------

    def drop(self, name, text, age=120):
        path = self.drops / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        old = path.stat().st_mtime - age
        os.utime(path, (old, old))
        return path

    def test_drop_folder_is_created_inside_publish_dir(self):
        self.file()
        self.assertTrue(self.drops.is_dir())

    def test_dropped_note_is_filed_privately(self):
        path = self.drop("Sleep routine.md", "---\ntitle: Wind-down routine\nproject: sleep-app\ncategory: nonsense\n---\n"
                                         "The user stops screens an hour before bed.\n")
        counts = self.file()
        self.assertEqual(counts, {"obsidian: queued": 1, "filed for review": 1})
        self.assertFalse(path.exists())
        text = self.inbox_notes()[0].read_text(encoding="utf-8")
        for expected in ('title: "Wind-down routine"', 'project: "sleep-app"', "category: personal_context",
                         'saved_by: "obsidian-connector"', "access: private", "Obsidian connector",
                         "The user stops screens an hour before bed."):
            self.assertIn(expected, text)

    def test_heading_or_file_name_becomes_title(self):
        self.drop("a.md", "# Running days\n\nThe user runs on Tuesdays.")
        self.drop("sub/Coffee.txt", "The user drinks decaf after noon.")
        self.drop("Untitled 3.md", "The user reads before bed.")
        self.file()
        titles = sorted(next(l for l in ingest.split_note(p.read_text(encoding="utf-8"))[0]
                             if l.startswith("title: ")) for p in self.inbox_notes())
        self.assertEqual(titles, ['title: "Coffee"', 'title: "Running days"', 'title: "The user reads before bed"'])

    def test_note_still_being_written_waits(self):
        path = self.drop("new.md", "The user likes tea.", age=0)
        self.assertEqual(self.file(), {"obsidian: changed in the last minute (next run)": 1})
        self.assertTrue(path.exists())

    def test_refused_drop_leaves_groks_reach(self):
        path = self.drop("key.md", "My OpenAI key is sk-proj-abcdefghijklmnopqrstuvwxyz0123456789")
        self.drop("long.md", "x" * (G.MAX_SAVE_TEXT + 1))
        counts = self.file()
        self.assertEqual(sum(counts.values()), 2)
        self.assertTrue(all(o.startswith("obsidian: refused") for o in counts))
        self.assertFalse(path.exists())
        self.assertEqual(len(list((self.state / inbox.REFUSED).iterdir())), 2)
        self.assertEqual(self.inbox_notes(), [])
        self.assertNotIn("sk-proj", (self.state / inbox.LOG).read_text())

    def test_rate_limited_drops_stay_for_next_run(self):
        for n in range(G.SAVES_PER_HOUR + 2):
            self.drop(f"n{n:02}.md", f"Fact number {n} about the user.")
        counts = self.file()
        self.assertEqual(counts["obsidian: queued"], G.SAVES_PER_HOUR)
        self.assertEqual(counts["obsidian: rate limited (next run)"], 2)
        self.assertEqual(len(list(self.drops.glob("*.md"))), 2)

    def test_hidden_files_and_dry_run_untouched(self):
        hidden = self.drop(".obsidian/workspace.md", "settings")
        path = self.drop("fact.md", "The user likes hiking.")
        with mock.patch("sys.stdout"):
            counts = inbox.run(self.vault, self.queue, self.state, RULES, dry_run=True, drop_dir=self.drops)
        self.assertEqual(counts, {"obsidian: would be queued": 1})
        self.assertTrue(path.exists() and hidden.exists())
        self.assertEqual(self.queued(), [])

    def test_dropped_note_is_never_auto_approved(self):
        self.drop("fact.md", "The user chose SwiftUI.")
        self.file()
        self.run_policy_and_publish()
        self.assertIn("access: private", self.inbox_notes()[0].read_text(encoding="utf-8"))
        self.assertFalse((self.publish_dir / "memories.jsonl").exists()
                         and "SwiftUI" in (self.publish_dir / "memories.jsonl").read_text())

    def test_publish_leaves_drop_folder_alone(self):
        path = self.drop("fact.md", "The user likes hiking.", age=0)
        self.run_policy_and_publish()
        self.assertTrue(path.exists())

    # --- Review and publishing ------------------------------------------------

    def run_policy_and_publish(self):
        with mock.patch("sys.stdout"), mock.patch.object(policy, "load_policy", return_value=APPROVE_ALL):
            for path, text in policy.memory_notes(self.vault):
                event, outcome, reason, _, new = policy.plan_note(text, APPROVE_ALL, RULES)
                if new != text:
                    path.write_text(new, encoding="utf-8")
            return publish.Publisher(self.vault, self.publish_dir, self.state,
                                     policy_path=self.root / "missing.json").sync()

    def test_policy_never_auto_approves_and_manual_approval_publishes(self):
        self.save(text="The user chose SwiftUI for the sleep app.", project="sleep-app")
        self.file()
        self.run_policy_and_publish()
        note = self.inbox_notes()[0]
        text = note.read_text(encoding="utf-8")
        self.assertIn("access: private", text)
        self.assertIn("policy_outcome: review", text)
        self.assertNotIn("mem-mcp", (self.publish_dir / "memories.jsonl").read_text()
                         if (self.publish_dir / "memories.jsonl").exists() else "")

        note.write_text(text.replace("access: private", "access: approved"), encoding="utf-8")
        self.run_policy_and_publish()
        published = [json.loads(l) for l in (self.publish_dir / "memories.jsonl").read_text().splitlines()]
        self.assertEqual([r["attribution"] for r in published], ["mcp_saved"])
        self.assertEqual(published[0]["statement"], "The user chose SwiftUI for the sleep app.")
        # Once approved and published, the read tools serve it.
        result = self.rpc(self.reader, "tools/call", {"name": "search_memory", "arguments": {"query": "SwiftUI"}})
        self.assertEqual(result["structuredContent"]["results"][0]["id"], published[0]["id"])


if __name__ == "__main__":
    unittest.main()
