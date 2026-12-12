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
        env = patch.dict(os.environ, {"DESK_ROOT": str(self.root), "DESK_MACHINE": "test-bot"})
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
            f"{text}\n\nLinks:\nrelease-plan: {self.url(self.item)}\nsnapshots: {self.url(self.snapshots)}",
        )

    def test_already_linked_in_either_form(self):
        for link in (self.url(self.item), f"{links.PORTAL}/#a{self.digest(self.item)[:10]}"):
            with self.subTest(link=link):
                text = f"Review release-plan ({link}) and `snapshots`."
                self.assertEqual(links.append_links(text), f"{text}\n\nLinks:\nsnapshots: {self.url(self.snapshots)}")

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
        self.assertEqual(links.append_links(text), f"{text}\n\nLinks:\nremote-ask: {self.url(remote)}")
