from tests import live_manager_guard  # noqa: F401
import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import herdr_telegram as handoff
import owner_alert
from durable_store import DurableStore, StoreError

ROOT = Path(__file__).resolve().parents[1]
OWNER = {"chat_id": 4242, "owner_user_id": 4242}


class SenderStateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.sent = []

    def send(self, request):
        self.sent.append(request)
        return {"alert": "queued"}

    def check(self, state, minute, text="", **options):
        return owner_alert.alert(
            "site", state, text, send=self.send, now=minute * 60.0, directory=self.directory, **options,
        )

    def test_alerts_only_when_the_state_changes(self):
        self.check("up", 0)
        self.check("up", 1)
        self.assertEqual(self.sent, [])
        self.check("down", 2, "HTTP 503")
        self.check("down", 3)
        self.check("down", 4)
        self.assertEqual([request["text"] for request in self.sent], ["DOWN: site\nHTTP 503"])
        self.assertEqual(set(self.sent[0]), {"action", "key", "event", "text"})
        self.assertEqual(self.sent[0]["action"], "owner-alert")

    def test_first_run_down_alerts_and_first_run_up_is_silent(self):
        self.check("down", 0)
        self.assertEqual(len(self.sent), 1)
        owner_alert.alert("other", "up", "", send=self.send, now=0.0, directory=self.directory)
        self.assertEqual(len(self.sent), 1)

    def test_reminders_are_spaced_by_the_interval(self):
        for minute in range(0, 181):
            self.check("down", minute)
        texts = [request["text"] for request in self.sent]
        self.assertEqual(texts[0], "DOWN: site")
        self.assertEqual(texts[1:], ["STILL DOWN for 1h: site", "STILL DOWN for 2h: site", "STILL DOWN for 3h: site"])

    def test_reminder_interval_is_configurable(self):
        for minute in range(0, 31):
            self.check("down", minute, remind_minutes=10)
        self.assertEqual(len(self.sent), 4)

    def test_recovery_reports_the_outage_duration(self):
        self.check("up", 0)
        self.check("down", 5)
        self.check("down", 6)
        self.check("up", 5 + 6 * 60 + 20)
        self.check("up", 400)
        self.assertEqual(self.sent[-1]["text"], "RECOVERED after 6h 20m: site")
        self.assertEqual(len(self.sent), 2)

    def test_no_recovery_message_when_the_outage_was_never_reported(self):
        def failing(request):
            raise StoreError("The Herdr relay did not respond.")
        with self.assertRaises(StoreError):
            owner_alert.alert("site", "down", "", send=failing, now=0.0, directory=self.directory)
        self.check("up", 1)
        self.assertEqual(self.sent, [])

    def test_failed_alert_is_retried_with_the_same_event_id(self):
        attempts = []

        def failing(request):
            attempts.append(request)
            raise StoreError("The Herdr relay did not respond.")
        with self.assertRaises(StoreError):
            owner_alert.alert("site", "down", "", send=failing, now=0.0, directory=self.directory)
        self.check("down", 1)
        self.check("down", 2)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["event"], attempts[0]["event"])
        self.assertEqual(self.sent[0]["text"], "DOWN: site")

    def test_rate_limit_per_key_and_overall(self):
        for minute in range(0, 20):
            self.check("down" if minute % 2 == 0 else "up", minute)
        self.assertEqual(len(self.sent), owner_alert.PER_KEY_PER_HOUR)
        self.sent.clear()
        for index in range(40):
            owner_alert.alert(f"key-{index}", "down", "", send=self.send, now=7200.0, directory=self.directory,
                              per_key=100, overall=5)
        self.assertEqual(len(self.sent), 5)

    def test_text_is_plain_and_capped(self):
        text = owner_alert.plain_text("a\x00b\x1b[31m ‮evil\n\n" + "x" * 900, owner_alert.TEXT_LIMIT)
        self.assertEqual(len(text), owner_alert.TEXT_LIMIT)
        self.assertTrue(text.endswith("…"))
        self.assertNotIn("\x00", text)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("‮", text)
        self.assertTrue(text.startswith("a b [31m evil\nxxx"))

    def test_duration_formatting(self):
        self.assertEqual(owner_alert.duration(0), "0m")
        self.assertEqual(owner_alert.duration(22784), "6h 19m")
        self.assertEqual(owner_alert.duration(26 * 3600 + 60), "1d 2h 1m")


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = DurableStore(self.root / "controller.sqlite3")
        self.addCleanup(self.store.close)
        self.request = {"action": "owner-alert", "key": "site", "event": "down-abc", "text": "DOWN: site"}

    def test_queues_one_plain_message_to_the_owner_private_chat(self):
        result = owner_alert.queue_owner_alert(self.store, OWNER, "mmc-bot", dict(self.request, text="*x* <b>y</b>"))
        self.assertEqual(result, {"alert": "queued"})
        again = owner_alert.queue_owner_alert(self.store, OWNER, "mmc-bot", dict(self.request, text="*x* <b>y</b>"))
        self.assertEqual(again, {"alert": "queued"})
        message = self.store.claim_outbox("sender")
        self.assertEqual(message.method, "sendMessage")
        self.assertEqual(message.params["chat_id"], 4242)
        self.assertEqual(message.params["text"], "mmc-bot · *x* <b>y</b>")
        self.assertNotIn("parse_mode", message.params)
        self.assertNotIn("message_thread_id", message.params)
        self.assertIsNone(self.store.claim_outbox("sender"))

    def test_refuses_a_group_or_mismatched_paired_chat(self):
        for config in ({"chat_id": -10012345}, {"chat_id": 4242, "owner_user_id": 99}, {}):
            with self.assertRaises(owner_alert.AlertError):
                owner_alert.queue_owner_alert(self.store, config, "mmc-bot", self.request)
        self.assertIsNone(self.store.claim_outbox("sender"))

    def test_refuses_any_extra_field_such_as_a_chat(self):
        for extra in ({"chat_id": -100}, {"parse_mode": "HTML"}, {"address": "t1"}):
            with self.assertRaisesRegex(owner_alert.AlertError, "only a key"):
                owner_alert.queue_owner_alert(self.store, OWNER, "mmc-bot", {**self.request, **extra})
        with self.assertRaisesRegex(owner_alert.AlertError, "alert key"):
            owner_alert.queue_owner_alert(self.store, OWNER, "mmc-bot", dict(self.request, key="Bad Key"))
        self.assertIsNone(self.store.claim_outbox("sender"))

    def test_caps_the_text_and_rate_limits_each_source(self):
        owner_alert.queue_owner_alert(self.store, OWNER, "mmc-bot", dict(self.request, text="y" * 5000))
        message = self.store.claim_outbox("sender")
        self.assertEqual(len(message.params["text"]), owner_alert.MESSAGE_LIMIT)
        for index in range(1, owner_alert.RECEIVER_PER_SOURCE_PER_HOUR):
            owner_alert.queue_owner_alert(self.store, OWNER, "mmc-bot", dict(self.request, event=f"e-{index}"), now=100.0)
        with self.assertRaisesRegex(owner_alert.AlertError, "hourly limit"):
            owner_alert.queue_owner_alert(self.store, OWNER, "mmc-bot", dict(self.request, event="late"), now=100.0)
        owner_alert.queue_owner_alert(self.store, OWNER, "slam-bot", dict(self.request, event="late"), now=100.0)


class RelayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.request = {"action": "owner-alert", "key": "site", "event": "down-abc", "text": "DOWN: site"}
        self.config = {"peers": {"mmc-bot": {"ssh": "tc-mmc", "group": "Lovely"},
                                 "mac": {"outbound_only": True, "group": "Lovely"}}}

    def serve(self, peer, request):
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch.object(
            handoff, "relay_configuration", return_value=self.config
        ), patch.object(handoff.bridge, "CONFIG_DIR", self.root), patch.object(
            handoff.bridge, "load_config", return_value=OWNER
        ), patch.object(handoff, "peer_terminal") as callback, patch("sys.stdin", io.StringIO(json.dumps(request))):
            try:
                return handoff.serve_relay(peer)
            finally:
                callback.assert_not_called()

    def outbox(self):
        with DurableStore(self.root / "controller.sqlite3") as store:
            rows = store.connection.execute("SELECT operation_id, params_json FROM outbox_messages").fetchall()
        return [(row["operation_id"], json.loads(row["params_json"])) for row in rows]

    def test_peer_relay_queues_only_to_the_owner(self):
        self.assertEqual(self.serve("mmc-bot", self.request), {"alert": "queued"})
        self.assertEqual(self.serve("mac", dict(self.request, event="down-def")), {"alert": "queued"})
        rows = self.outbox()
        self.assertEqual([operation for operation, _ in rows],
                         ["owner-alert:mmc-bot:site:down-abc", "owner-alert:mac:site:down-def"])
        self.assertEqual({params["chat_id"] for _, params in rows}, {4242})

    def test_peer_relay_refuses_other_fields_unknown_peers_and_the_hub_direction(self):
        with self.assertRaisesRegex(StoreError, "only a key"):
            self.serve("mmc-bot", dict(self.request, chat_id=-10012345))
        with self.assertRaisesRegex(StoreError, "not configured"):
            self.serve("stranger", self.request)
        # The hub direction: a peer's forced command serves only its own relay actions.
        with self.assertRaisesRegex(StoreError, "supports only"):
            self.serve(None, self.request)
        self.assertEqual(self.outbox(), [])

    def test_owner_alert_does_not_open_other_actions_to_outbound_peers(self):
        with self.assertRaisesRegex(StoreError, "supports linking"):
            self.serve("mac", {"action": "reply", "address": "t1", "target_id": "t1:" + "a" * 64})

    def test_sender_uses_the_hub_when_configured(self):
        with patch.object(handoff, "relay_configuration", return_value={"hub": "tc-hub"}), patch.object(
            handoff, "relay_call", return_value={"alert": "queued"}
        ) as call:
            self.assertEqual(handoff.send_owner_alert(self.request), {"alert": "queued"})
        call.assert_called_once_with("tc-hub", self.request, timeout=40)


class CommandTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = {**os.environ, "HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
                    "XDG_CONFIG_HOME": str(self.root / "config")}
        self.env.pop("HC_TERMINAL_ID", None)

    def command(self, *args, stdin=""):
        return subprocess.run(
            [sys.executable, str(ROOT / "herdr_telegram.py"), "alert-owner", *args],
            input=stdin, capture_output=True, text=True, env=self.env, timeout=60,
        )

    def test_not_configured_exits_zero_with_one_log_line(self):
        result = self.command("--key", "site", "--state", "down", "--text", "HTTP 503")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertRegex(result.stderr.strip(), r"^alert-owner: site down: not sent\. Telegram is not configured here")
        self.assertEqual(len(result.stderr.strip().splitlines()), 1)
        # Not marked as notified, so it is sent once Telegram is configured.
        record = json.loads((self.root / "state/telegram-control/owner-alerts/site.json").read_text())
        self.assertFalse(record["notified"])

    def test_bad_arguments_exit_non_zero(self):
        for args in (("--key", "Bad Key", "--state", "down"), ("--key", "site", "--state", "sideways"),
                     ("--state", "down"), ("--key", "site", "--state", "down", "--remind-minutes", "0")):
            result = self.command(*args)
            self.assertEqual(result.returncode, 2, args)
            self.assertIn("usage:", result.stderr)

    def test_text_is_read_from_stdin_and_capped(self):
        sent = []
        args = argparse.Namespace(key="site", state="down", text=None, remind_minutes=60)
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}), patch(
            "sys.stdin", io.StringIO("curl: (7) refused\n" + "z" * 5000)
        ), patch("sys.stderr", io.StringIO()):
            self.assertEqual(owner_alert.run(args, lambda request: sent.append(request) or {"alert": "queued"}), 0)
        text = sent[0]["text"]
        self.assertTrue(text.startswith("DOWN: site\ncurl: (7) refused\nzzz"))
        self.assertLessEqual(len(text), len("DOWN: site\n") + owner_alert.TEXT_LIMIT)

    def test_unexpected_send_errors_still_exit_zero(self):
        args = argparse.Namespace(key="site", state="down", text="x", remind_minutes=60)
        log = io.StringIO()
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}), patch("sys.stderr", log):
            self.assertEqual(owner_alert.run(args, lambda request: 1 / 0), 0)
        self.assertIn("retrying on a later run", log.getvalue())


if __name__ == "__main__":
    unittest.main()
