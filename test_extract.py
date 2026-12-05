import json
from pathlib import Path
import tempfile
import unittest

import extract
import ingest


def msg(uuid, sender, text, extra=()):
    return {"uuid": uuid, "sender": sender, "text": text, "created_at": "2026-05-01T10:00:00Z",
            "parent_message_uuid": None, "attachments": [], "files": [],
            "content": [{"type": "text", "text": text}, *extra]}


USER_LINE = "I have decided to build the backend in Rust for this product."
AI_LINE = "You should definitely move the whole system to Kubernetes next quarter."


def chat():
    return {"uuid": "conv-1", "name": "Stack chat", "created_at": "2026-05-01T10:00:00Z",
            "updated_at": "2026-05-01T11:00:00Z",
            "chat_messages": [
                msg("m0", "human", USER_LINE,
                    [{"type": "injected_prompt_block", "prompt": "INJECTED SECRET"}]),
                msg("m1", "assistant", AI_LINE,
                    [{"type": "thinking", "thinking": "THINKING SECRET"}]),
                msg("m2", "human", "Yes, I agree, let's go with Kubernetes then."),
            ]}


def memory(**changes):
    item = {"title": "Rust backend", "statement": "The user chose Rust.",
            "category": "technical_decision", "origin": "user_stated", "message": 0,
            "quote": "decided to build the backend in Rust", "project": "Stack",
            "subject": "backend language", "flags": [], "revises": None}
    item.update(changes)
    return item


class FakeModel:
    def __init__(self, memories):
        self.memories, self.calls = memories, []

    def __call__(self, system, user):
        self.calls.append(user)
        return {"memories": self.memories}


class ExtractTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.vault = self.root / "vault"
        (self.vault / "02-Conversations").mkdir(parents=True)
        self.state = self.root / "state"
        self.export = self.root / "conversations.json"
        self.export.write_text(json.dumps([chat()]), encoding="utf-8")
        ingest.run([("claude", self.export)], self.vault, state_dir=self.state)

    def extract(self, model):
        return extract.run(self.vault, model, "fake", state_dir=self.state)

    def notes(self):
        return sorted((self.vault / "03-Memories").glob("*.md"))

    def only_note(self):
        notes = self.notes()
        self.assertEqual(len(notes), 1)
        return notes[0].read_text(encoding="utf-8")

    def test_note_has_provenance_and_is_private(self):
        self.extract(FakeModel([memory()]))
        text = self.only_note()
        for expected in ("type: memory", "access: private", "attribution: user_stated",
                         'source_conversation_id: "claude-conv-1"', 'source_message_ids: ["m0"]',
                         "extracted_at:", "source_conversation: \"[[claude-", "User said:"):
            self.assertIn(expected, text)

    def test_invented_quote_is_rejected(self):
        stats = self.extract(FakeModel([memory(quote="I will quit my job and move abroad")]))
        self.assertEqual(self.notes(), [])
        self.assertEqual(stats["rejected: quote not found"], 1)

    def test_quote_from_a_different_message_is_rejected(self):
        self.extract(FakeModel([memory(message=1)]))
        self.assertEqual(self.notes(), [])

    def test_ai_recommendation_cannot_become_user_statement(self):
        stats = self.extract(FakeModel([memory(
            message=1, quote="move the whole system to Kubernetes", origin="user_stated")]))
        self.assertIn("attribution: ai_suggested", self.only_note())
        self.assertIn("AI said:", self.only_note())
        self.assertEqual(stats["attribution corrected"], 1)

    def test_confirmation_must_cite_user_after_ai_message(self):
        self.extract(FakeModel([memory(
            message=2, quote="let's go with Kubernetes", origin="user_confirmed_ai_suggestion")]))
        self.assertIn("attribution: user_confirmed_ai_suggestion", self.only_note())

    def test_confirmation_without_prior_ai_message_is_downgraded(self):
        self.extract(FakeModel([memory(origin="user_confirmed_ai_suggestion")]))
        self.assertIn("attribution: user_stated", self.only_note())

    def test_hidden_content_is_not_sent_to_model(self):
        model = FakeModel([])
        self.extract(model)
        sent = "\n".join(model.calls)
        self.assertIn(USER_LINE, sent)
        self.assertNotIn("INJECTED SECRET", sent)
        self.assertNotIn("THINKING SECRET", sent)

    def test_rerun_skips_and_keeps_review_edits(self):
        self.extract(FakeModel([memory()]))
        path = self.notes()[0]
        path.write_text(path.read_text(encoding="utf-8").replace(
            "access: private", "access: approved"), encoding="utf-8")
        model = FakeModel([memory()])
        stats = self.extract(model)
        self.assertEqual(model.calls, [])
        self.assertEqual(stats["conversations skipped (already extracted)"], 1)
        self.assertIn("access: approved", path.read_text(encoding="utf-8"))

    def test_changed_conversation_keeps_existing_memory(self):
        self.extract(FakeModel([memory()]))
        path = self.notes()[0]
        path.write_text(path.read_text(encoding="utf-8") + "\nReviewed.\n", encoding="utf-8")
        changed = chat()
        changed["chat_messages"].append(msg("m3", "human", "One more thought about it all."))
        self.replace_export(changed)
        stats = self.extract(FakeModel([memory()]))
        self.assertEqual(stats["conversations processed (incremental)"], 1)
        self.assertEqual(stats["rejected: cites already-extracted message"], 1)
        self.assertIn("Reviewed.", path.read_text(encoding="utf-8"))

    def test_full_reextract_keeps_existing_memory(self):
        self.extract(FakeModel([memory()]))
        path = self.notes()[0]
        path.write_text(path.read_text(encoding="utf-8") + "\nReviewed.\n", encoding="utf-8")
        changed = chat()
        changed["chat_messages"][2]["content"][0]["text"] = "Actually, no Kubernetes."
        self.replace_export(changed)
        stats = self.extract(FakeModel([memory()]))
        self.assertEqual(stats["conversations processed (full)"], 1)
        self.assertEqual(stats["already existed"], 1)
        self.assertIn("Reviewed.", path.read_text(encoding="utf-8"))

    def replace_export(self, conversation):
        for archived in (self.vault / "01-Raw-Exports" / "claude").glob("*.json"):
            archived.chmod(0o600)
            archived.write_text(json.dumps([conversation]), encoding="utf-8")

    def saved_state(self):
        return json.loads((self.state / "extraction.json").read_text(encoding="utf-8"))

    def grown(self):
        changed = chat()
        changed["updated_at"] = "2026-05-02T00:00:00Z"
        changed["chat_messages"].append(msg("m3", "human", "I will also hire a Rust contractor next month."))
        return changed

    def test_grown_conversation_sends_only_new_messages_plus_context(self):
        self.extract(FakeModel([memory()]))
        self.replace_export(self.grown())
        model = FakeModel([memory(message=3, quote="hire a Rust contractor next month", title="Hire")])
        stats = self.extract(model)
        self.assertEqual(stats["conversations processed (incremental)"], 1)
        self.assertEqual(len(model.calls), 1)
        prompt = model.calls[0]
        self.assertIn("[Message 3 | USER]", prompt)
        self.assertIn("[Message 2 | USER]", prompt)  # Context.
        self.assertNotIn("[Message 0 | USER]", prompt)  # Older than the context window.
        entry = self.saved_state()["conversations"]["claude:conv-1"]
        self.assertEqual(entry["watermark"], 4)
        self.assertEqual(len(entry["memory_ids"]), 2)  # Old memory kept, new one added.
        self.assertEqual(len(self.notes()), 2)

    def test_same_content_in_new_json_shape_is_skipped(self):
        self.extract(FakeModel([memory()]))
        reshaped = chat()
        reshaped["extra_api_field"] = 1
        reshaped["chat_messages"][0]["attachments"] = [{"file_name": "x", "extracted_content": "y"}]
        self.replace_export(reshaped)
        model = FakeModel([memory()])
        stats = self.extract(model)
        self.assertEqual(model.calls, [])
        self.assertEqual(stats["conversations skipped (already extracted)"], 1)

    def test_pending_reports_mode(self):
        self.extract(FakeModel([memory()]))
        self.assertEqual(extract.pending(self.vault, "fake", state_dir=self.state), [])
        self.replace_export(self.grown())
        self.assertEqual([mode for _, mode in extract.pending(self.vault, "fake", state_dir=self.state)],
                         ["incremental"])
        self.assertEqual([mode for _, mode in extract.pending(self.vault, "other-model", state_dir=self.state)],
                         ["full"])

    def write_v1_state(self, entries):
        (self.state / "extraction.json").write_text(json.dumps(entries), encoding="utf-8")

    def test_v1_state_is_refused_until_migrated(self):
        self.write_v1_state({})
        with self.assertRaises(SystemExit) as raised:
            self.extract(FakeModel([]))
        self.assertIn("--migrate-state", str(raised.exception))

    def test_migrated_entry_is_skipped_then_backfilled_and_grows_incrementally(self):
        conversation = ingest.read_export("claude", self.export)[0]
        self.write_v1_state({"conv-1": {"source_hash": conversation["hash"], "prompt_version": 1,
                                        "model": "fake", "memory_ids": ["mem-old"], "at": "x"}})
        extract.run_migration(state_dir=self.state)
        self.assertEqual(len(list(self.state.glob("extraction.v1.*.json"))), 1)
        model = FakeModel([memory()])
        stats = self.extract(model)
        self.assertEqual(model.calls, [])
        self.assertEqual(stats["conversations skipped (already extracted)"], 1)
        entry = self.saved_state()["conversations"]["claude:conv-1"]
        self.assertEqual((entry["watermark"], entry["content_hash"], entry["memory_ids"]),
                         (3, conversation["content_hash"], ["mem-old"]))
        self.replace_export(self.grown())
        stats = self.extract(FakeModel([]))
        self.assertEqual(stats["conversations processed (incremental)"], 1)

    def test_migration_with_unknown_id_writes_nothing(self):
        self.write_v1_state({"nowhere": {"source_hash": "x"}})
        before = (self.state / "extraction.json").read_bytes()
        with self.assertRaises(SystemExit):
            extract.run_migration(state_dir=self.state)
        self.assertEqual(before, (self.state / "extraction.json").read_bytes())

    def test_revision_links_within_response(self):
        self.extract(FakeModel([
            memory(), memory(message=2, quote="let's go with Kubernetes", title="K8s", revises=0)]))
        texts = [p.read_text(encoding="utf-8") for p in self.notes()]
        self.assertEqual(sum('revises: "[[mem-' in text for text in texts), 1)

    def test_failed_conversation_stays_pending(self):
        def broken(system, user):
            raise ValueError("bad json")
        stats = self.extract(broken)
        self.assertEqual(stats["conversations failed"], 1)
        self.assertEqual(self.extract(FakeModel([]))["conversations processed"], 1)

    def test_long_message_is_fully_covered(self):
        items = [{"number": 0, "who": "user", "text": "a" * 40000 + "TAIL"}]
        joined = "".join(p[2] for chunk in extract.build_chunks(items) for p in chunk)
        self.assertIn("TAIL", joined)
        self.assertTrue(all(sum(len(p[2]) for p in c) <= extract.CHUNK_CHARS
                            for c in extract.build_chunks(items)))

    def test_rejects_remote_endpoint(self):
        with self.assertRaises(SystemExit):
            extract.LocalModel(url="https://api.example.com/v1/chat/completions")

    def test_parse_response_strips_reasoning(self):
        self.assertEqual(extract.parse_response('<think>{"x":1}</think>\n{"memories": []}'),
                         {"memories": []})

    def test_local_model_retries_once_on_non_json(self):
        model = extract.LocalModel()
        replies = ["```text\nnot json\n```", '{"memories": []}']
        sent = []
        model.send = lambda payload: (sent.append(payload["messages"][1]["content"]), replies.pop(0))[1]
        self.assertEqual(model("system", "transcript"), {"memories": []})
        self.assertEqual(sent[0], "transcript")
        self.assertIn("not a JSON object", sent[1])

    def test_local_model_gives_up_after_second_failure(self):
        model = extract.LocalModel()
        model.send = lambda payload: "still not json"
        with self.assertRaises(ValueError):
            model("system", "transcript")


if __name__ == "__main__":
    unittest.main()
