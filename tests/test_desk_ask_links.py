import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import desk_ask_links as links


class DeskAskLinksTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.desk = self.root / "team" / "project"
        (self.desk / "ASKS").mkdir(parents=True)
        (self.desk / "DESK.md").touch()
        env = patch.dict(os.environ, {
            "DESK_ROOT": str(self.root), "DESK_MACHINE": "test-bot",
            "XDG_CONFIG_HOME": str(self.root / "config"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.item = self.write_ask("release-plan")
        self.snapshots = self.write_ask("snapshots")
        self.closed = self.write_ask("closed-ask", "closed")

    def write_ask(self, key, state="open"):
        (self.desk / "ASKS" / f"{key}.json").write_text(json.dumps({"key": key, "state": state}))
        return f"test-bot:{self.desk.resolve()}:{key}"

    def digest(self, identity):
        return hashlib.sha256(identity.encode()).hexdigest()[:16]

    def url(self, identity):
        return f"{links.PORTAL}/item/{self.digest(identity)}"

    def test_plain_and_quoted_open_keys_each_get_one_link(self):
        text = "Review release-plan and `snapshots`, then revisit release-plan."
        self.assertEqual(
            links.append_links(text),
            f"{text}\n\nLinks:\n{self.url(self.item)}\n{self.url(self.snapshots)}",
        )

    def test_already_linked_in_either_form(self):
        for link in (self.url(self.item), f"{links.PORTAL}/#a{self.digest(self.item)[:10]}"):
            with self.subTest(link=link):
                text = f"Review release-plan ({link}) and `snapshots`."
                self.assertEqual(links.append_links(text), f"{text}\n\nLinks:\n{self.url(self.snapshots)}")

    def test_closed_ask_ordinary_word_and_partial_matches_are_left_alone(self):
        text = "Take snapshots for closed-ask. Ignore pre-release-plan, release-planner, release-plan_v2."
        self.assertEqual(links.append_links(text), text)
        self.assertIn(self.url(self.snapshots), links.append_links("The snapshots ask is open."))

    def test_hq_snapshot_includes_remote_asks_and_local_close_supersedes_it(self):
        snapshot = self.root / "hq" / "data" / "asks.json"
        snapshot.parent.mkdir(parents=True)
        remote = "remote-bot:/srv/desks/infra:remote-ask"
        snapshot.write_text(json.dumps({"asks": [
            {"id": remote, "key": "remote-ask"},
            {"id": self.closed, "key": "closed-ask"},
        ]}))
        text = "Check remote-ask and closed-ask."
        self.assertEqual(links.append_links(text), f"{text}\n\nLinks:\n{self.url(remote)}")

    def test_ask_colon_mentions(self):
        for text in ("Check ask:snapshots.", "Check ask: snapshots.", "Check ask:‘snapshots’."):
            with self.subTest(text=text):
                self.assertIn(self.url(self.snapshots), links.append_links(text))

    def test_invalid_machine_config_leaves_text_unchanged(self):
        config = self.root / "config" / "desk" / "machine"
        config.parent.mkdir(parents=True)
        config.write_bytes(b"\xff")
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config.parent.parent), "DESK_MACHINE": ""}):
            with self.assertLogs("desk_ask_links", level="WARNING") as logs:
                self.assertEqual(links.append_links("Check release-plan."), "Check release-plan.")
        self.assertEqual(len(logs.output), 1)

    def test_invalid_ask_data_leaves_text_unchanged_even_with_origin_ref(self):
        (self.desk / "ASKS" / "release-plan.json").write_bytes(b"\xff")
        text = "Check release-plan."
        with self.assertLogs("desk_ask_links", level="WARNING") as logs:
            self.assertEqual(links.append_links(text, {self.digest(self.item): "release-plan"}), text)
        self.assertEqual(len(logs.output), 1)

    def test_locally_closed_ask_cannot_be_revived_by_origin(self):
        text = "Check closed-ask."
        ref = self.digest(self.closed)
        for claimed_ref in (ref, f"#a{ref[:10]}"):
            with self.subTest(ref=claimed_ref):
                self.assertEqual(links.append_links(text, {claimed_ref: "closed-ask"}), text)

    def test_malformed_snapshot_id_does_not_produce_a_link(self):
        snapshot = self.root / "hq" / "data" / "asks.json"
        snapshot.parent.mkdir(parents=True)
        for invalid in ("made-up:remote-ask", "remote-bot:relative/path:remote-ask",
                        ":/srv/desks/remote:remote-ask", "#a01234567890", "0123456789abcdef0"):
            with self.subTest(identity=invalid):
                snapshot.write_text(json.dumps({"asks": [{"id": invalid, "key": "remote-ask"}]}))
                text = "Check remote-ask."
                self.assertEqual(links.append_links(text), text)

    def test_meeting_review_key_is_absent_from_footer(self):
        key = "meeting-review-synthetic-private-title"
        identity = self.write_ask(key)
        text = f"Check {key}."
        self.assertEqual(links.append_links(text), f"{text}\n\nLinks:\n{self.url(identity)}")

    def test_full_and_legacy_refs_for_the_same_ask_get_one_link(self):
        text = "Check remote-ask."
        full = "0123456789abcdef"
        anchor = "#a0123456789"
        refs = {full: "remote-ask", anchor: "remote-ask", full + "0": "remote-ask"}
        self.assertEqual(links.append_links(text, refs), f"{text}\n\nLinks:\n{links.PORTAL}/item/{full}")
        self.assertEqual(
            links.append_links(text, {anchor: "remote-ask"}), f"{text}\n\nLinks:\n{links.PORTAL}/{anchor}"
        )

    def test_origin_read_failure_leaves_text_unchanged_at_the_hub(self):
        text = "Check release-plan."
        self.assertEqual(links.append_links(text, False), text)

    def test_lookup_discards_partial_links_when_file_count_is_exhausted(self):
        text = "Check release-plan and ask:snapshots."
        with patch.object(links, "MAX_FILES", 3), self.assertLogs("desk_ask_links") as logs:
            self.assertEqual(links.append_links(text), text)
        self.assertEqual(len(logs.output), 1)

    def test_lookup_discards_partial_links_when_byte_budget_is_exhausted(self):
        text = "Check release-plan and ask:snapshots."
        largest_record = max(path.stat().st_size for path in (self.desk / "ASKS").iterdir())
        with patch.object(links, "MAX_TOTAL_BYTES", largest_record + 1), self.assertLogs("desk_ask_links") as logs:
            self.assertEqual(links.append_links(text), text)
        self.assertEqual(len(logs.output), 1)
