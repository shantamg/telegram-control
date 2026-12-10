"""Hub cutover: record topic icons, delete every topic in one explicit step, reuse the icons."""

from __future__ import annotations
from tests import live_manager_guard  # noqa: F401

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import herdr_telegram as handoff
import topic_icons
from durable_store import DurableStore, StoreError


CHAT, OTHER_CHAT = -10012345, -10099999


class TopicIconTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = DurableStore(self.root / "controller.sqlite3")
        self.addCleanup(self.store.close)
        self.store.authorize_and_bind_forum_workspace(
            chat_id=CHAT, display_name="Lovely", project_path=str(self.root),
        )
        self.icons = self.root / "topic-icons.json"
        self.update_id = 0
        relay = patch.object(handoff, "relay_configuration", return_value={"spaces": {"Lovely": "Lovely"}})
        relay.start()
        self.addCleanup(relay.stop)

    def update(self, message: dict) -> None:
        self.update_id += 1
        self.store.connection.execute(
            "INSERT INTO telegram_updates (update_id, raw_json, received_at, ingest_state) VALUES (?, ?, ?, 'accepted')",
            (self.update_id, json.dumps({"update_id": self.update_id, "message": message}), time.time()),
        )

    def message_in(self, thread: int, *, chat: int = CHAT, created: dict | None = None, edited: dict | None = None):
        message = {"message_id": 1000 + self.update_id, "chat": {"id": chat}, "message_thread_id": thread,
                   "is_topic_message": True, "text": "hi"}
        if created is not None:
            message["reply_to_message"] = {"message_id": thread, "forum_topic_created": created}
        if edited is not None:
            message["forum_topic_edited"] = edited
            message.pop("text")
        self.update(message)

    def bind(self, target_id: str, thread: int, name: str):
        return self.store.ensure_surface_binding(CHAT, "task", name, "herdr", target_id, thread)

    def outbox(self):
        return [(row["operation_id"], row["method"], json.loads(row["params_json"])) for row in
                self.store.connection.execute("SELECT operation_id, method, params_json FROM outbox_messages")]

    def test_latest_edit_wins_over_creation_and_an_empty_edit_removes_the_icon(self):
        self.message_in(7, created={"name": "Plates", "icon_color": 7322096, "icon_custom_emoji_id": "111"})
        self.message_in(7, edited={"icon_custom_emoji_id": "222"})
        self.message_in(8, created={"name": "Old", "icon_color": 16766590, "icon_custom_emoji_id": "333"})
        self.message_in(8, edited={"icon_custom_emoji_id": ""})
        self.message_in(9, created={"name": "Plain", "icon_color": 9367192})
        seen = topic_icons.seen_icons(
            (row["update_id"], row["raw_json"]) for row in self.store.connection.execute("SELECT * FROM telegram_updates"))
        self.assertEqual(seen[(CHAT, 7)]["emoji"], "222")
        self.assertIsNone(seen[(CHAT, 8)]["emoji"])
        self.assertEqual(seen[(CHAT, 9)]["created"], {"name": "Plain", "icon_color": 9367192})

    def test_collect_lists_bound_lead_and_hand_made_topics_with_icons(self):
        lead = self.bind("t3t:" + "a" * 64, 7, "lovely-lead")
        handoff.reserve_state(self.store, "herdr-lead::/home/ubuntu/desks/lovely/lovely",
                              {"binding_id": lead.binding_id, "machine": "", "desk": "/home/ubuntu/desks/lovely/lovely"})
        self.bind("mmc-bot/t53:" + "b" * 64, 8, "Plates")
        self.message_in(7, created={"name": "lovely-lead", "icon_color": 7322096, "icon_custom_emoji_id": "111"})
        self.message_in(8, created={"name": "Plates", "icon_color": 16766590})
        self.message_in(8, edited={"icon_custom_emoji_id": "444", "name": "Plates!"})
        self.message_in(12, created={"name": "Owner notes", "icon_color": 13338331, "icon_custom_emoji_id": "555"})
        self.message_in(20, chat=OTHER_CHAT, created={"name": "Elsewhere", "icon_color": 1})  # not a bound group
        deleted = self.bind("t9:" + "c" * 64, 9, "Gone")
        self.store.enqueue_api_call("x", "deleteForumTopic", {"chat_id": CHAT, "message_thread_id": 9})
        self.store.connection.execute("UPDATE outbox_messages SET state = 'sent'")
        topics = {t["thread_id"]: t for t in topic_icons.collect_topics(self.store, machine="lovely-bot", spaces={"Lovely": "Lovely"})}
        self.assertEqual(sorted(topics), [7, 8, 12])
        self.assertEqual((topics[7]["kind"], topics[7]["machine"], topics[7]["desk"]),
                         ("lead", "lovely-bot", "/home/ubuntu/desks/lovely/lovely"))
        self.assertEqual((topics[7]["icon_custom_emoji_id"], topics[7]["icon_color"], topics[7]["space"]),
                         ("111", 7322096, "Lovely"))
        self.assertEqual((topics[8]["kind"], topics[8]["machine"], topics[8]["name"], topics[8]["icon_custom_emoji_id"]),
                         ("herdr", "mmc-bot", "Plates!", "444"))
        self.assertEqual((topics[12]["kind"], topics[12]["name"], topics[12]["icon_custom_emoji_id"]),
                         ("other", "Owner notes", "555"))
        self.assertNotIn(deleted.message_thread_id, topics)

    def test_a_topic_never_seen_is_recorded_as_unknown(self):
        self.bind("t1:" + "a" * 64, 7, "Quiet")
        [topic] = topic_icons.collect_topics(self.store, machine="lovely-bot")
        self.assertFalse(topic["icon_known"])
        self.assertIsNone(topic["icon_custom_emoji_id"])

    def test_dry_run_records_icons_and_deletes_nothing(self):
        self.bind("t1:" + "a" * 64, 7, "One")
        self.message_in(7, created={"name": "One", "icon_color": 7322096, "icon_custom_emoji_id": "111"})
        result = handoff.retire_topics(self.store, self.icons, dry_run=True, machine="lovely-bot")
        self.assertEqual([(t["name"], t["icon_custom_emoji_id"]) for t in result["would_delete"]], [("One", "111")])
        self.assertEqual(self.outbox(), [])
        record = json.loads(self.icons.read_text())
        self.assertEqual(record["machine"], "lovely-bot")
        self.assertEqual(record["topics"][0]["icon_color"], 7322096)
        self.assertEqual(self.icons.stat().st_mode & 0o777, 0o600)

    def test_delete_requires_the_record_and_deletes_every_topic(self):
        one = self.bind("t1:" + "a" * 64, 7, "One")
        self.message_in(12, created={"name": "Owner notes", "icon_color": 1})
        with self.assertRaisesRegex(StoreError, "dry-run first"):
            handoff.retire_topics(self.store, self.icons, dry_run=False)
        handoff.retire_topics(self.store, self.icons, dry_run=True, machine="lovely-bot")
        result = handoff.retire_topics(self.store, self.icons, dry_run=False, machine="lovely-bot")
        self.assertEqual(len(result["deleted"]), 2)
        operations = self.outbox()
        self.assertEqual({(m, p["message_thread_id"]) for _, m, p in operations},
                         {("deleteForumTopic", 7), ("deleteForumTopic", 12)})
        self.assertEqual(self.store.connection.execute(
            "SELECT state FROM surface_bindings WHERE binding_id = ?", (one.binding_id,)).fetchone()["state"], "revoked")

    def test_delete_refuses_a_topic_that_appeared_after_the_dry_run(self):
        self.bind("t1:" + "a" * 64, 7, "One")
        handoff.retire_topics(self.store, self.icons, dry_run=True, machine="lovely-bot")
        self.bind("t2:" + "b" * 64, 8, "New")
        with self.assertRaisesRegex(StoreError, "dry-run again"):
            handoff.retire_topics(self.store, self.icons, dry_run=False)
        self.assertEqual(self.outbox(), [])

    def test_retire_is_refused_on_a_relaying_host_and_is_its_own_command(self):
        with patch.object(handoff, "hub_configured", return_value=True):
            with self.assertRaisesRegex(StoreError, "on the Telegram receiver"):
                handoff.run_retire_topics(type("A", (), {"icons": None, "dry_run": True, "machine": None})())
        install = (Path(handoff.__file__).parent / "deploy" / "herdr-host.py").read_text()
        self.assertNotIn("retire-topics", install)

    def record(self, topics):
        topic_icons.write_record(self.icons, topics, machine="lovely-bot")

    def test_icon_for_matches_a_desk_lead_then_a_name_in_its_group(self):
        self.record([
            {"group": "Lovely", "name": "lovely-lead", "kind": "lead", "machine": "lovely-bot",
             "desk": "/d/lovely", "icon_custom_emoji_id": "111", "icon_color": 7322096, "icon_known": True},
            {"group": "Lovely", "name": "Plates", "kind": "herdr", "icon_custom_emoji_id": "444",
             "icon_color": 16766590, "icon_known": True},
            {"group": "Lovely", "name": "Quiet", "kind": "herdr", "icon_known": False},
        ])
        lead = topic_icons.icon_for("Scheduler 4", "lovely-lead (renamed)", machine="lovely-bot", desk="/d/lovely", path=self.icons)
        self.assertEqual(lead, {"icon_custom_emoji_id": "111", "icon_color": 7322096})
        self.assertEqual(topic_icons.icon_for("lovely", "plates", path=self.icons),
                         {"icon_custom_emoji_id": "444", "icon_color": 16766590})
        self.assertEqual(topic_icons.icon_for("Lovely", "Quiet", path=self.icons), {})
        self.assertEqual(topic_icons.icon_for("Other", "Plates", path=self.icons), {})
        self.assertEqual(topic_icons.icon_for("Lovely", "Plates", path=self.root / "missing.json"), {})

    def link(self, api_results):
        terminal = handoff.Terminal("t1", "t1:agent-one", self.root, "idle")
        with patch.object(handoff.bridge, "read_token", return_value="fake"), patch.object(
            handoff.bridge, "api_call", side_effect=api_results,
        ) as api, patch.object(topic_icons, "icons_path", return_value=self.icons):
            handoff.link_topic(self.store, terminal, "Plates", None)
        return [call.kwargs for call in api.call_args_list if call.args[1] == "createForumTopic"]

    def test_a_new_topic_reuses_the_recorded_icon(self):
        self.record([{"group": "Lovely", "name": "Plates", "kind": "herdr", "icon_custom_emoji_id": "444",
                      "icon_color": 16766590, "icon_known": True}])
        calls = self.link([{"type": "supergroup", "is_forum": True}, {"message_thread_id": 7}])
        self.assertEqual(calls, [{"chat_id": CHAT, "name": "Plates", "icon_custom_emoji_id": "444", "icon_color": 16766590}])

    def test_a_rejected_icon_never_fails_the_link(self):
        self.record([{"group": "Lovely", "name": "Plates", "kind": "herdr", "icon_custom_emoji_id": "999",
                      "icon_known": True}])
        error = handoff.bridge.BridgeError("Telegram API createForumTopic failed: Bad Request: invalid custom emoji")
        calls = self.link([{"type": "supergroup", "is_forum": True}, error, {"message_thread_id": 7}])
        self.assertEqual(calls[-1], {"chat_id": CHAT, "name": "Plates"})


if __name__ == "__main__":
    unittest.main()
