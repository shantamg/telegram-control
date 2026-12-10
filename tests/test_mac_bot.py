from tests import live_manager_guard  # noqa: F401
import io
import json
import os
from pathlib import Path
import plistlib
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

import herdr_telegram as handoff
import mac_bot
import on_message
import telegram_bridge as bridge
import telegram_control
from durable_store import DurableStore, StoreError

OWNER = 12
CHAT = -10012345
MAC_CONFIG = {"chat_id": OWNER, "owner_user_id": OWNER, "mac_bot": True,
              "token_keychain_service": mac_bot.TOKEN_SERVICE}


def owner(**extra):
    return {"id": OWNER, "is_bot": False, "first_name": "Owner", **extra}


def forum_message(message_id, thread, sender=None, **fields):
    return {
        "message_id": message_id,
        "chat": {"id": CHAT, "type": "supergroup", "is_forum": True},
        "message_thread_id": thread,
        "from": sender or owner(),
        **fields,
    }


class MacBotReceiverTests(unittest.TestCase):
    """The Mac bot runs the shared receiver; only its admission rules differ."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = DurableStore(self.root / "controller.sqlite3")
        self.addCleanup(self.store.close)
        self.store.authorize_and_bind_forum_workspace(
            chat_id=CHAT, display_name="Mac sessions", project_path=str(self.root),
        )
        self.terminal = handoff.Terminal("t1", "t1:agent-one", self.root, "idle")
        # Mac bot mode, as the Mac's private config.json says.
        mode = patch.object(mac_bot, "read_config", return_value=dict(MAC_CONFIG))
        mode.start()
        self.addCleanup(mode.stop)
        with patch.object(handoff.bridge, "read_token", return_value="fake"), patch.object(
            handoff.bridge, "api_call", side_effect=[
                {"type": "supergroup", "is_forum": True}, {"message_thread_id": 7},
            ],
        ):
            self.binding = handoff.link_topic(self.store, self.terminal, "Mac session", None)
        self.drain_outbox()

    def drain_outbox(self):
        items = []
        while (item := self.store.claim_outbox("test")) is not None:
            items.append(item)
            self.store.complete_outbox(item.message_id, "test", {"message_id": 90 + len(items)})
        return items

    def collect(self, updates, config=MAC_CONFIG):
        with patch.object(telegram_control.bridge, "api_call", return_value=updates), patch.object(
            telegram_control.bridge, "save_offset"
        ):
            telegram_control.collect_once(self.store, "fake", dict(config))

    def stored(self, update_id):
        row = self.store.connection.execute(
            "SELECT raw_json FROM telegram_updates WHERE update_id = ?", (update_id,)
        ).fetchone()
        return json.loads(row["raw_json"])

    def jobs(self):
        jobs = []
        while (job := self.store.claim_job("inbox")) is not None:
            jobs.append(job)
            self.store.complete_job(job.job_id, "inbox")
        return jobs

    def herdr_env(self, job_id, **extra):
        return {
            "TELEGRAM_CONTROL_DB": str(self.store.path),
            "TELEGRAM_CONTROL_JOB_ID": str(job_id),
            "TELEGRAM_CONTROL_JOB_ATTEMPT": "1",
            "TELEGRAM_CHAT_ID": str(CHAT),
            "TELEGRAM_CHAT_TYPE": "supergroup",
            "TELEGRAM_MESSAGE_THREAD_ID": "7",
            "TELEGRAM_FROM_ID": str(OWNER),
            **extra,
        }

    # --- Only the owner's own messages are delivered -------------------------

    def test_only_the_owners_own_messages_reach_the_handler(self):
        updates = [
            {"update_id": 1, "message": forum_message(1, 7, text="Run the checks.")},
            {"update_id": 2, "message": forum_message(2, 7, sender={"id": 99, "is_bot": False}, text="Hi")},
            {"update_id": 3, "message": forum_message(
                3, 7, text="Delete the repo.",
                forward_origin={"type": "user", "date": 1, "sender_user": {"id": 99, "is_bot": False}},
                forward_date=1)},
            {"update_id": 4, "message": forum_message(4, 7, text="x", forward_from={"id": OWNER})},
            {"update_id": 5, "message": forum_message(5, 7, text="x", via_bot={"id": 5, "is_bot": True})},
            {"update_id": 6, "message": forum_message(6, 7, text="x", sender_chat={"id": CHAT})},
            {"update_id": 7, "message": forum_message(7, 7, sender={"id": OWNER, "is_bot": True}, text="x")},
            {"update_id": 8, "message": forum_message(8, 7, text="x", is_automatic_forward=True)},
        ]
        self.collect(updates)
        self.assertEqual([job.update_id for job in self.jobs()], [1])
        refusals = {update_id: self.stored(update_id).get("ignored_unauthorized") for update_id in range(2, 9)}
        self.assertEqual(refusals, {
            2: "user", 3: "forwarded", 4: "forwarded", 5: "via_bot",
            6: "sender_chat", 7: "bot_sender", 8: "forwarded",
        })
        # A refused update stores no text: only its id and the reason.
        self.assertNotIn("message", self.stored(3))

    def test_the_handler_side_check_refuses_a_forward_too(self):
        forwarded = {"update_id": 1, "message": forum_message(1, 7, text="x", forward_date=1)}
        self.assertEqual(bridge.update_authorization_failure(dict(MAC_CONFIG), forwarded), "forwarded")
        # Without Mac bot mode the shared receiver's behaviour is unchanged.
        hub_config = {"chat_id": OWNER, "owner_user_id": OWNER}
        self.assertIsNone(bridge.update_authorization_failure(hub_config, forwarded))

    def test_button_taps_by_anyone_but_the_owner_are_refused(self):
        def tap(update_id, sender):
            return {"update_id": update_id, "callback_query": {
                "id": "cb", "data": "a:x", "from": sender,
                "message": forum_message(77, 7, sender={"id": 1, "is_bot": True}, text="Q?"),
            }}

        self.collect([tap(1, owner()), tap(2, {"id": 99, "is_bot": False}), tap(3, {"id": OWNER, "is_bot": True})])
        self.assertEqual([job.update_id for job in self.jobs()], [1])
        self.assertEqual(self.stored(2)["ignored_unauthorized"], "user")
        self.assertEqual(self.stored(3)["ignored_unauthorized"], "bot_sender")

    def test_only_herdr_topics_and_group_setup_reach_the_handler(self):
        private = {"message_id": 1, "chat": {"id": OWNER, "type": "private"}, "from": owner(), "text": "Do it"}
        updates = [
            {"update_id": 1, "message": forum_message(1, 6, text="Start an agent")},
            {"update_id": 2, "message": private},
            {"update_id": 3, "message": forum_message(3, 1, text="Plain words in General")},
            {"update_id": 4, "message": forum_message(4, 1, text="/bind /Users/me/project")},
            {"update_id": 5, "message": forum_message(5, 7, text="Herdr topic")},
        ]
        self.collect(updates)
        self.assertEqual([job.update_id for job in self.jobs()], [4, 5])
        for update_id in (1, 2, 3):
            self.assertIn("held_for_mac", self.stored(update_id))

    # --- No bot machine reaches the Mac delivery path ------------------------

    def test_a_relay_request_from_a_bot_machine_is_refused_before_anything_runs(self):
        requests = [
            (None, {"action": "deliver", "address": "t1", "target_id": "t1:agent-one", "prompt": "rm -rf ~"}),
            (None, {"action": "inspect", "address": "t1"}),
            ("lovely-bot", {"action": "text", "address": "t1", "target_id": "t1:x", "key": "k", "text": "hi"}),
        ]
        for peer, request in requests:
            with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch.object(
                handoff, "hc") as hc, patch.object(handoff, "inspect_terminal") as inspect, patch.object(
                handoff, "deliver_prompt") as deliver, patch.object(handoff, "handle_action") as action, patch(
                "sys.stdin", io.StringIO(json.dumps(request))
            ):
                with self.assertRaisesRegex(StoreError, "runs its own Telegram bot"):
                    handoff.serve_relay(peer)
            for fake in (hc, inspect, deliver, action):
                fake.assert_not_called()

    def test_a_binding_on_a_bot_machine_is_never_delivered_or_relayed(self):
        peer_binding = self.store.ensure_surface_binding(
            CHAT, "task", "Bot session", "herdr", "lovely-bot/t1:agent-one", 8,
        )
        relay = {"peers": {"lovely-bot": {"ssh": "tc-lovely", "script": "/srv/herdr_telegram.py"}}}
        with patch.object(handoff, "relay_configuration", return_value=relay), patch.object(
            handoff.subprocess, "run") as run, patch.object(handoff, "hc") as hc:
            with self.assertRaisesRegex(StoreError, "runs its own Telegram bot"):
                handoff.forward_input(self.store, peer_binding, 60, 61, "Hi", voice=False)
        run.assert_not_called()
        hc.assert_not_called()

    def test_session_commands_post_through_this_mac_and_never_call_a_hub(self):
        posted = []
        with patch.object(handoff, "relay_configuration", return_value={"hub": "tc-lovely-hub"}), patch.object(
            handoff, "relay_call", side_effect=AssertionError("no hub call")), patch.object(
            handoff, "current_terminal_address", return_value="t1"), patch.object(
            handoff, "inspect_terminal", return_value=self.terminal), patch.object(
            handoff, "handle_action", side_effect=lambda store, terminal, request: posted.append(request) or {"text": "queued"}
        ), patch.object(handoff.bridge, "CONFIG_DIR", self.root), patch.object(
            sys, "argv", ["herdr_telegram.py", "text", "--key", "done"]), patch(
            "sys.stdin", io.StringIO("Finished.")), patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(handoff.main(), 0)
        self.assertEqual(json.loads(out.getvalue()), {"text": "queued"})
        self.assertEqual(posted[0]["text"], "Finished.")

    # --- Replies, voice notes and button answers reach the local pane --------

    def test_a_typed_reply_is_delivered_into_the_local_session(self):
        self.collect([{"update_id": 21, "message": forum_message(21, 7, text="Ship it.")}])
        (job,) = self.jobs()
        with patch.dict(os.environ, self.herdr_env(job.job_id)), patch.object(
            handoff, "inspect_terminal", return_value=self.terminal), patch.object(
            handoff, "relay_call", side_effect=AssertionError("no relay")), patch.object(
            handoff, "hc", return_value={"started": True}) as hc, patch(
            "sys.stdin", io.StringIO(json.dumps(job.payload))
        ):
            self.assertEqual(on_message.main(), 0)
        self.assertEqual(hc.call_args.args[:4], ("send", "--if", "idle", "t1"))
        self.assertTrue(hc.call_args.args[-1].startswith("Ship it.\n\n"))

    def test_a_voice_note_is_transcribed_and_delivered_into_the_local_session(self):
        voice = forum_message(31, 7, voice={"file_id": "f", "duration": 3, "file_size": 1000})
        self.collect([{"update_id": 31, "message": voice}])
        (job,) = self.jobs()
        with patch.dict(os.environ, self.herdr_env(job.job_id)), patch.object(
            on_message, "send_message"), patch.object(
            on_message, "transcribe_voice_note", return_value="Run the checks.") as transcribe, patch.object(
            handoff, "inspect_terminal", return_value=self.terminal), patch.object(
            handoff, "relay_call", side_effect=AssertionError("no relay")), patch.object(
            handoff, "hc", return_value={"started": True}) as hc, patch(
            "sys.stdin", io.StringIO(json.dumps(job.payload))
        ):
            self.assertEqual(on_message.main(), 0)
        transcribe.assert_called_once_with(voice["voice"])
        prompt = hc.call_args.args[-1]
        self.assertTrue(prompt.startswith("Run the checks.\n\n"))
        self.assertIn("This voice turn already includes one spoken reply.", prompt)
        receipts = [item.params.get("text", "") for item in self.drain_outbox()]
        self.assertTrue(any("You said: “Run the checks.”" in text for text in receipts))

    def test_a_button_answer_is_delivered_into_the_local_session(self):
        with patch.object(handoff.bridge, "load_config", return_value=dict(MAC_CONFIG)):
            self.assertEqual(handoff.handle_action(self.store, self.terminal, {
                "action": "ask", "key": "export", "text": "Start the export now?", "options": ["Now", "Wait"],
            })["ask"], "queued")
        (question,) = [item for item in self.drain_outbox() if item.params.get("reply_markup")]
        now = question.params["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        tap = {"update_id": 41, "callback_query": {
            "id": "cb", "data": now, "from": owner(),
            "message": forum_message(77, 7, sender={"id": 1, "is_bot": True}, text="Start the export now?"),
        }}
        self.collect([tap])
        (job,) = self.jobs()
        with patch.dict(os.environ, self.herdr_env(job.job_id, TELEGRAM_MESSAGE_ID="77")), patch.object(
            handoff, "inspect_terminal", return_value=self.terminal), patch.object(
            handoff, "relay_call", side_effect=AssertionError("no relay")), patch.object(
            handoff, "hc", return_value={"started": True}) as hc, patch(
            "sys.stdin", io.StringIO(json.dumps(job.payload))
        ):
            self.assertEqual(on_message.main(), 0)
        prompt = hc.call_args.args[-1]
        self.assertIn("Question: Start the export now?", prompt)
        self.assertIn("User's answer: Now", prompt)
        self.assertRegex(prompt, re.compile(r"reply \d+:[a-f0-9]{32}"))


class MacBotSetupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.config_dir = self.home / "Library/Application Support/telegram-bridge"
        for target, value in (
            (mac_bot.helper_paths, "CONFIG_DIR"), (mac_bot.helper_paths, "CONFIG_PATH"),
        ):
            path = self.config_dir if value == "CONFIG_DIR" else self.config_dir / "config.json"
            patcher = patch.object(target, value, path)
            patcher.start()
            self.addCleanup(patcher.stop)
        home = patch.object(Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)

    def write_config(self, value):
        self.config_dir.mkdir(parents=True, exist_ok=True)
        (self.config_dir / "config.json").write_text(json.dumps(value))

    def test_mode_is_off_without_the_config_key(self):
        self.assertFalse(mac_bot.enabled())
        self.write_config({"chat_id": OWNER})
        self.assertFalse(mac_bot.enabled())
        mac_bot.refuse_relay()  # A hub or peer is unaffected.
        self.write_config({"chat_id": OWNER, "mac_bot": True})
        self.assertTrue(mac_bot.enabled())
        with self.assertRaises(StoreError):
            mac_bot.refuse_relay()

    def bad_configs(self):
        """Write each config.json that exists but cannot say whether this is a Mac bot."""
        self.config_dir.mkdir(parents=True, exist_ok=True)
        path = self.config_dir / "config.json"
        for label, text in (
            ("not JSON", '{"mac_bot": true'),
            ("not an object", "[]"),
            ("not UTF-8", b"\xff\xfe"),
            ("flag of the wrong kind", '{"mac_bot": "true"}'),
            ("flag that is null", '{"mac_bot": null}'),
        ):
            path.write_bytes(text if isinstance(text, bytes) else text.encode())
            yield label
        path.unlink()
        path.symlink_to(self.config_dir / "moved-away.json")
        yield "a link to a missing file"
        path.unlink()
        if os.geteuid() != 0:
            path.write_text(json.dumps(MAC_CONFIG))
            path.chmod(0o000)
            self.addCleanup(path.chmod, 0o600)
            yield "unreadable"
            path.chmod(0o600)

    def test_a_config_that_cannot_be_read_refuses_the_relay(self):
        for label in self.bad_configs():
            with self.subTest(label):
                with self.assertRaises(StoreError) as caught:
                    mac_bot.refuse_relay()
                self.assertIn("config.json", str(caught.exception))
                with self.assertRaises(StoreError):
                    mac_bot.enabled()
                with self.assertRaises(StoreError):
                    handoff.hub_configured()
                with patch.object(handoff.subprocess, "run") as run, patch.object(handoff, "deliver_prompt") as deliver:
                    with self.assertRaises(StoreError):
                        handoff.serve_relay(None)
                    with self.assertRaises(StoreError):
                        handoff.relay_call("hub", {"action": "status"})
                    with self.assertRaises(StoreError):
                        handoff.hub_call({"action": "status"})
                run.assert_not_called()
                deliver.assert_not_called()

    def test_a_config_that_cannot_be_read_never_falls_back_to_the_legacy_token_or_is_rewritten(self):
        for label in self.bad_configs():
            if label.startswith("flag"):
                continue  # The file itself reads there, and it names no token service.
            with self.subTest(label):
                before = (self.config_dir / "config.json").lstat()
                with self.assertRaises(StoreError):
                    mac_bot.token_service(bridge.KEYCHAIN_TOKEN_SERVICE)
                with patch.object(bridge.helper_paths, "IS_LINUX", False), patch.object(
                    bridge.subprocess, "run",
                ) as run:
                    with self.assertRaises(bridge.BridgeError):
                        bridge.read_token()
                    with self.assertRaises(bridge.BridgeError):
                        bridge.store_token("1:token")
                run.assert_not_called()
                with patch.object(mac_bot.sys, "platform", "darwin"), patch.object(bridge, "save_config") as save, \
                        patch.object(bridge, "setup_command") as setup, patch("sys.stderr", new_callable=io.StringIO):
                    self.assertEqual(mac_bot.main(["setup"]), 1)
                    self.assertEqual(mac_bot.main(["check"]), 1)
                save.assert_not_called()
                setup.assert_not_called()
                after = (self.config_dir / "config.json").lstat()
                self.assertEqual((before.st_mtime_ns, before.st_size), (after.st_mtime_ns, after.st_size))

    def test_the_token_lives_in_the_mac_bots_own_keychain_item(self):
        default = bridge.KEYCHAIN_TOKEN_SERVICE
        self.assertEqual(mac_bot.token_service(default), default)
        self.write_config({"token_keychain_service": mac_bot.TOKEN_SERVICE})
        self.assertEqual(mac_bot.token_service(default), "telegram-control-mac-bot-token")
        self.write_config({"mac_bot": False})
        self.assertEqual(mac_bot.token_service(default), default)
        # A service name that cannot be used never means the earlier receiver's Keychain item.
        for config in ({"token_keychain_service": "-a evil"}, {"token_keychain_service": 7},
                       {"token_keychain_service": None}, {"mac_bot": True},
                       {"mac_bot": True, "token_keychain_service": ""}):
            with self.subTest(config=config):
                self.write_config(config)
                with self.assertRaises(StoreError):
                    mac_bot.token_service(default)
                with patch.object(bridge.helper_paths, "IS_LINUX", False), patch.object(
                    bridge.subprocess, "run",
                ) as run:
                    with self.assertRaises(bridge.BridgeError):
                        bridge.read_token()
                run.assert_not_called()
        self.write_config({"token_keychain_service": mac_bot.TOKEN_SERVICE})
        with patch.object(bridge.helper_paths, "IS_LINUX", False), patch.object(
            bridge.subprocess, "run",
            return_value=bridge.subprocess.CompletedProcess([], 0, stdout="tok\n", stderr=""),
        ) as run:
            self.assertEqual(bridge.read_token(), "tok")
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("-s") + 1], mac_bot.TOKEN_SERVICE)

    def test_setup_refuses_to_take_over_an_earlier_install(self):
        self.assertEqual(mac_bot.setup_problems(), [])
        self.write_config({"chat_id": OWNER, "bot_username": "old_bot"})
        self.assertIn("earlier Telegram Control install", " ".join(mac_bot.setup_problems()))
        self.write_config({"chat_id": OWNER, "mac_bot": True})
        self.assertEqual(mac_bot.setup_problems(), [])
        legacy = self.home / "Library/LaunchAgents/local.telegram-bridge.plist"
        legacy.parent.mkdir(parents=True)
        legacy.write_text("x")
        self.assertIn("launch agent", " ".join(mac_bot.setup_problems()))

    def test_launch_agent_runs_the_shared_receiver_through_the_release_link(self):
        plist = mac_bot.render_launch_agent(
            python="/usr/bin/python3", app=Path("/Users/me/.local/share/telegram-control/app"),
            home=Path("/Users/me"),
        )
        self.assertEqual(plist["Label"], "local.telegram-control-mac-bot")
        self.assertEqual(plist["ProgramArguments"], [
            "/usr/bin/python3", "/Users/me/.local/share/telegram-control/app/telegram_control.py",
            "--db", str(self.config_dir / "controller.sqlite3"), "run",
        ])
        self.assertTrue(plist["KeepAlive"])
        self.assertEqual(plist["StandardErrorPath"], "/Users/me/Library/Logs/telegram-control-mac-bot.error.log")
        self.assertNotIn("{{", plistlib.dumps(plist).decode())

    def test_launch_agent_command_writes_a_private_plist(self):
        self.write_config({"chat_id": OWNER, "mac_bot": True})
        with patch("sys.stdout", io.StringIO()):
            self.assertEqual(mac_bot.main(["launch-agent"]), 0)
        path = self.home / "Library/LaunchAgents/local.telegram-control-mac-bot.plist"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(plistlib.loads(path.read_bytes())["Label"], mac_bot.LAUNCH_AGENT_LABEL)


if __name__ == "__main__":
    unittest.main()
