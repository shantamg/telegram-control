import base64
import io
import json
import os
from pathlib import Path
import re
import signal
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch

import herdr_telegram as handoff
import on_message
import telegram_control
from durable_store import DurableStore, HerdrReceiptStage, StoreError


class HerdrTelegramTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = DurableStore(self.root / "controller.sqlite3")
        self.addCleanup(self.store.close)
        self.store.authorize_and_bind_forum_workspace(
            chat_id=-10012345,
            display_name="Example project",
            project_path=str(self.root),
        )
        self.terminal = handoff.Terminal("t1", "t1:agent-one", self.root, "idle")

    def create_topic(self):
        with patch.object(handoff.bridge, "read_token", return_value="fake"), patch.object(
            handoff.bridge, "api_call", side_effect=[
                {"type": "supergroup", "is_forum": True},
                {"message_thread_id": 7},
            ],
        ) as api:
            binding = handoff.link_topic(self.store, self.terminal, "Example", None)
            self.assertEqual(binding.target_type, "herdr")
            self.assertEqual(api.call_count, 2)
        return binding

    def test_terminal_identity_is_independent_of_caller_timezone(self):
        row = {
            "address": "t1",
            "state": "live",
            "pid": os.getpid(),
            "created_ms": 1,
            "cwd": str(self.root),
            "status": {"app": "claude-code", "state": "idle"},
        }
        with patch.object(
            handoff, "hc", side_effect=[row, {"core": {"id": "core-one"}}, {"text": ""}] * 2
        ), patch.object(handoff, "agent_process", return_value=os.getpid()), patch.object(
            handoff, "provider_session_id", return_value="session-one"
        ):
            with patch.dict(os.environ, {"TZ": "America/Los_Angeles"}):
                pacific = handoff.inspect_terminal("t1")
            with patch.dict(os.environ, {"TZ": "UTC"}):
                utc = handoff.inspect_terminal("t1")

        self.assertEqual(pacific.target_id, utc.target_id)

    def test_setup_dialog_the_agent_does_not_report_makes_it_blocked(self):
        row = {
            "address": "t1",
            "state": "live",
            "pid": os.getpid(),
            "created_ms": 1,
            "cwd": str(self.root),
            "status": {"app": "claude-code", "state": "done"},
        }
        screen = (Path(__file__).parent / "fixtures/claude-auto-mode-setup-dialog.txt").read_text()
        with patch.object(
            handoff, "hc", side_effect=[row, {"core": {"id": "core-one"}}, {"text": screen}]
        ), patch.object(handoff, "agent_process", return_value=os.getpid()), patch.object(
            handoff, "provider_session_id", return_value="session-one"
        ):
            terminal = handoff.inspect_terminal("t1")
        self.assertEqual(terminal.status, "blocked: setup dialog")
        self.assertNotIn(terminal.status, handoff.DELIVERABLE_STATUSES)

    def test_repeated_handoff_reuses_topic_without_creating_managed_agent(self):
        binding = self.create_topic()
        with patch.object(handoff.bridge, "api_call") as api:
            again = handoff.link_topic(self.store, self.terminal, "Different title", None)
        self.assertEqual(again, binding)
        api.assert_not_called()
        self.assertIsNone(self.store.resolve_forum_subject(binding.chat_id, 7))
        self.assertEqual(handoff.detached_worker.telegram_topic_url(binding), "https://t.me/c/12345/7")
        self.assertEqual(
            self.store.outbox_operation_state(f"herdr-topic:{binding.binding_id}:intro"),
            "queued",
        )

    def test_uncertain_topic_create_is_not_retried(self):
        with patch.object(handoff.bridge, "read_token", return_value="fake"), patch.object(
            handoff.bridge, "api_call", side_effect=[
                {"type": "supergroup", "is_forum": True},
                handoff.bridge.BridgeError("Could not reach Telegram."),
            ],
        ) as api:
            with self.assertRaises(handoff.bridge.BridgeError):
                handoff.link_topic(self.store, self.terminal, "Example", None)
            with self.assertRaisesRegex(StoreError, "unknown result"):
                handoff.link_topic(self.store, self.terminal, "Example", None)
        self.assertEqual(api.call_count, 2)

    def herdr_env(self, binding, job_id, attempt):
        return {
            "TELEGRAM_CONTROL_DB": str(self.store.path),
            "TELEGRAM_CONTROL_JOB_ID": str(job_id),
            "TELEGRAM_CONTROL_JOB_ATTEMPT": str(attempt),
            "TELEGRAM_CHAT_ID": str(binding.chat_id),
            "TELEGRAM_CHAT_TYPE": "supergroup",
            "TELEGRAM_MESSAGE_THREAD_ID": "7",
            "TELEGRAM_FROM_ID": "12",
        }

    def test_working_agent_receives_prompt_without_idle_guard(self):
        binding = self.create_topic()
        working = handoff.Terminal("t1", "t1:agent-one", self.root, "working")
        update = {"message": {"message_id": 51, "text": "Also check the logs."}}
        with patch.dict(os.environ, self.herdr_env(binding, 31, 1)), patch.object(
            on_message, "send_message"
        ), patch.object(handoff, "inspect_terminal", return_value=working), patch.object(
            handoff, "hc"
        ) as hc, patch("sys.stdin", io.StringIO(json.dumps(update))):
            self.assertEqual(on_message.main(), 0)
        hc.assert_called_once()
        self.assertEqual(hc.call_args.args[:2], ("send", "t1"))

    def test_blocked_agent_retries_quietly_and_delivers_later(self):
        binding = self.create_topic()
        blocked = handoff.Terminal("t1", "t1:agent-one", self.root, "blocked")
        update = {"message": {"message_id": 52, "voice": {"duration": 3}}}
        notices = []
        for attempt in (1, 2):
            with patch.dict(os.environ, self.herdr_env(binding, 32, attempt)), patch.object(
                on_message, "send_message", side_effect=lambda text, **_: notices.append(text)
            ), patch.object(
                on_message, "transcribe_voice_note", return_value="Ship it."
            ), patch.object(handoff, "inspect_terminal", return_value=blocked), patch.object(
                handoff, "hc"
            ) as hc, patch("sys.stdin", io.StringIO(json.dumps(update))):
                self.assertEqual(on_message.main(), handoff.bridge.HERDR_BUSY_HANDLER_EXIT)
            hc.assert_not_called()
        self.assertEqual(notices, [])
        methods = []
        while (item := self.store.claim_outbox("test")) is not None:
            methods.append((item.method, item.params["text"]))
            self.store.complete_outbox(item.message_id, "test", {"message_id": 93})
        self.assertEqual(len([body for _, body in methods if "Transcribing" in body]), 1)
        self.assertEqual(len([body for method, body in methods
                              if method == "editMessageText" and "Waiting for Herdr" in body]), 1)
        # Once the agent is free, the same job delivers instead of being skipped.
        with patch.dict(os.environ, self.herdr_env(binding, 32, 3)), patch.object(
            on_message, "send_message"
        ), patch.object(
            on_message, "transcribe_voice_note", return_value="Ship it."
        ), patch.object(handoff, "inspect_terminal", return_value=self.terminal), patch.object(
            handoff, "hc"
        ) as hc, patch("sys.stdin", io.StringIO(json.dumps(update))):
            self.assertEqual(on_message.main(), 0)
        hc.assert_called_once()
        self.assertIn("Ship it.", hc.call_args.args[-1])

    def test_text_receipt_from_collection_through_retries_and_reply(self):
        binding = self.create_topic()
        message = {"message_id": 52, "from": {"id": 12}, "text": "Check the logs",
                   "chat": {"id": binding.chat_id, "type": "supergroup", "is_forum": True},
                   "message_thread_id": 7}
        updates = [{"update_id": 81, "message": message}] * 2
        with patch.object(telegram_control.bridge, "api_call", return_value=updates), patch.object(
            telegram_control.bridge, "save_offset"
        ):
            telegram_control.collect_once(self.store, "fake", {"chat_id": 12})
        intro = self.store.claim_outbox("sender")
        self.store.complete_outbox(intro.message_id, "sender", {"message_id": 93})
        receipt = self.store.claim_outbox("sender")
        self.assertIn("Queued", receipt.params["text"])
        self.assertEqual(receipt.params["reply_parameters"]["message_id"], 52)
        self.store.complete_outbox(receipt.message_id, "sender", {"message_id": 94})
        job = self.store.claim_job("inbox")
        blocked = handoff.Terminal("t1", self.terminal.target_id, self.root, "blocked")
        with patch.dict(os.environ, self.herdr_env(binding, job.job_id, 1)), patch.object(
            handoff, "inspect_terminal", side_effect=[blocked, blocked, self.terminal]
        ), patch.object(handoff, "hc", return_value={"started": True}) as hc:
            for _ in range(2):
                with self.assertRaises(handoff.HerdrBusy):
                    on_message.handle_herdr_topic(message)
            for _ in range(2):
                self.assertTrue(on_message.handle_herdr_topic(message))
        hc.assert_called_once()
        ticket = re.search(r"reply (\d+:[a-f0-9]{32})", hc.call_args.args[-1])[1]
        for _ in range(2):
            handoff.queue_reply(self.store, ticket, "Done.", self.terminal)
        for expected in ("blocked", "Herdr is working", "Done."):
            edit = self.store.claim_outbox("sender")
            self.assertEqual(edit.method, "editMessageText")
            self.assertEqual(edit.params["message_id"], 94)
            self.assertIn(expected, edit.params["text"])
            self.store.complete_outbox(edit.message_id, "sender", True)
        self.assertIsNone(self.store.claim_outbox("sender"))

    def test_collector_receipts_exclude_commands_other_owners_and_outbound_topics(self):
        binding = self.create_topic()
        self.store.ensure_surface_binding(binding.chat_id, "task", "One way", "herdr", "peer/t1:other", 8)
        updates = [
            {"update_id": index, "message": {
                "message_id": index, "chat": {"id": binding.chat_id, "type": "supergroup", "is_forum": True},
                "from": {"id": sender}, "text": text, "message_thread_id": thread,
            }}
            for index, (thread, sender, text) in enumerate([(7, 12, "/status"), (7, 99, "Hi"), (8, 12, "Hi")], 1)
        ]
        with patch.object(telegram_control.bridge, "api_call", return_value=updates), patch.object(
            telegram_control.bridge, "save_offset"
        ), patch.object(handoff, "relay_configuration", return_value={"peers": {"peer": {"outbound_only": True}}}):
            telegram_control.collect_once(self.store, "fake", {"chat_id": 12})
        self.assertFalse(self.store.connection.execute(
            "SELECT 1 FROM outbox_messages WHERE operation_id GLOB 'herdr-turn:*:receipt'"
        ).fetchone())

    def test_unconfirmed_send_is_never_repeated_or_reported_as_working(self):
        binding = self.create_topic()
        with patch.dict(os.environ, self.herdr_env(binding, 55, 1)), patch.object(
            handoff, "inspect_terminal", return_value=self.terminal
        ), patch.object(handoff, "hc", side_effect=TimeoutError) as hc:
            for _ in range(2):
                on_message.handle_herdr_topic({"message_id": 25, "text": "Review"})
        hc.assert_called_once()
        self.assertIsNone(handoff.read_state(self.store, "herdr-voice-pending:55:3"))
        failed = handoff.read_state(self.store, "herdr-voice-pending:55:4")
        self.assertIn("unconfirmed", failed["params"]["text"])

    def test_text_busy_retry_exhaustion_finishes_receipt(self):
        binding = self.create_topic()
        self.store.ingest_update({"update_id": 15, "message": {"text": "hello"}})
        job = self.store.claim_job("inbox")
        handoff.queue_text_receipt(self.store, binding, job.job_id, 25)
        self.assertEqual(self.store.fail_job(job.job_id, "inbox", "blocked", max_attempts=1,
                                             terminal_failure_text="Undelivered"), "dead")
        failed = handoff.read_state(self.store, f"herdr-voice-pending:{job.job_id}:4")
        self.assertEqual(failed["params"]["text"], "Undelivered")

    def test_core_status_mismatch_releases_turn_for_retry(self):
        binding = self.create_topic()
        with patch.object(handoff, "inspect_terminal", return_value=self.terminal), patch.object(
            handoff, "hc", side_effect=handoff.HerdrBusy("not ready for input")
        ):
            with self.assertRaises(handoff.HerdrBusy):
                handoff.forward_input(self.store, binding, 33, 53, "Hi", voice=False)
        self.assertIsNone(handoff.read_state(self.store, "herdr-turn:33"))

    def test_voice_routes_to_existing_terminal_and_replies_once(self):
        binding = self.create_topic()
        env = {
            "TELEGRAM_CONTROL_DB": str(self.store.path),
            "TELEGRAM_CONTROL_JOB_ID": "23",
            "TELEGRAM_CHAT_ID": str(binding.chat_id),
            "TELEGRAM_CHAT_TYPE": "supergroup",
            "TELEGRAM_MESSAGE_THREAD_ID": "7",
            "TELEGRAM_FROM_ID": "12",
        }
        update = {"message": {"message_id": 41, "voice": {"duration": 3}}}
        with patch.dict(os.environ, env), patch.object(
            on_message, "send_message"
        ), patch.object(
            on_message, "transcribe_voice_note", return_value="Run the checks."
        ), patch.object(
            handoff, "inspect_terminal", return_value=self.terminal
        ), patch.object(handoff, "hc", return_value={"started": True}) as hc, patch(
            "sys.stdin", io.StringIO(json.dumps(update))
        ):
            self.assertEqual(on_message.main(), 0)
            self.assertTrue(on_message.handle_herdr_topic(update["message"]))
        hc.assert_called_once()
        args = hc.call_args.args
        self.assertEqual(args[:4], ("send", "--if", "idle", "t1"))
        self.assertTrue(args[-1].startswith("Run the checks.\n\n"))
        ticket = re.search(r"reply (23:[a-f0-9]{32})", args[-1])[1]
        intro = self.store.claim_outbox("test")
        self.store.complete_outbox(intro.message_id, "test", {"message_id": 90})
        receipt = self.store.claim_outbox("test")
        self.assertIn("Transcribing", receipt.params["text"])
        self.store.complete_outbox(receipt.message_id, "test", {"message_id": 91})
        sending = self.store.claim_outbox("test")
        self.assertEqual(sending.method, "editMessageText")
        self.assertEqual(sending.params["message_id"], 91)
        self.assertTrue(sending.params["text"].endswith("You said: “Run the checks.”"))
        self.assertIsNone(self.store.claim_outbox("other-sender"))
        self.store.complete_outbox(sending.message_id, "test", True)
        working = self.store.claim_outbox("test")
        self.assertEqual(working.method, "editMessageText")
        self.assertEqual(working.params["message_id"], 91)
        self.assertIn("Herdr is working", working.params["text"])
        self.assertTrue(working.params["text"].endswith("You said: “Run the checks.”"))
        with patch.object(
            handoff.voice_responses, "synthesize_voice", return_value=self.root / "speech.ogg"
        ) as speech:
            wrong_session = handoff.Terminal("t1", "t1:agent-two", self.root, "idle")
            with self.assertRaisesRegex(StoreError, "changed or closed"):
                handoff.queue_reply(self.store, ticket, "Wrong session", wrong_session)
            handoff.queue_reply(self.store, ticket, "The checks passed.", self.terminal)
            handoff.queue_reply(self.store, ticket, "Repeated answer", self.terminal)
        speech.assert_called_once()
        self.store.complete_outbox(working.message_id, "test", True)
        deliveries = []
        while (item := self.store.claim_outbox("test")) is not None:
            deliveries.append(item)
            self.store.complete_outbox(item.message_id, "test", {"message_id": 92})
        self.assertCountEqual([item.method for item in deliveries], ["editMessageText", "sendVoice"])
        answer = next(item for item in deliveries if item.method == "editMessageText")
        self.assertEqual(answer.params, {"chat_id": binding.chat_id, "message_id": 91,
                                         "text": "The checks passed."})
        audio = next(item for item in deliveries if item.method == "sendVoice")
        self.assertEqual(audio.params["message_thread_id"], 7)
        self.assertEqual(audio.params["reply_parameters"]["message_id"], 41)
        self.store.stage_herdr_receipt_edit(23, HerdrReceiptStage.WORKING, {"text": "late working status"})
        self.assertIsNone(self.store.claim_outbox("test"))

    def test_herdr_only_receiver_holds_old_topics_and_dispatches_linked_ones(self):
        binding = self.create_topic()
        updates = [
            {"update_id": update_id, "message": {
                "chat": {"id": binding.chat_id, "type": "supergroup", "is_forum": True},
                "message_thread_id": thread_id,
                "from": {"id": 12},
                "text": "Test routing",
            }}
            for update_id, thread_id in [(71, 6), (72, 7)]
        ]
        config = {"chat_id": 12, "owner_user_id": 12, "herdr_only_receiver": True}
        with patch.object(telegram_control.bridge, "api_call", return_value=updates), patch.object(
            telegram_control.bridge, "save_offset"
        ):
            telegram_control.collect_once(self.store, "fake", config)
        job = self.store.claim_job("inbox")
        self.assertEqual(job.update_id, 72)
        self.assertIsNone(self.store.claim_job("inbox"))
        record = self.store.connection.execute(
            "SELECT raw_json FROM telegram_updates WHERE update_id = 71"
        ).fetchone()
        self.assertEqual(json.loads(record["raw_json"])["held_for_mac"], updates[0])

    def test_remote_prompt_uses_peer_script_and_terminal_identity(self):
        remote = handoff.Terminal("peer/t1", "peer/t1:agent-one", self.root, "idle")
        binding = self.store.ensure_surface_binding(
            -10012345, "task", "Remote", "herdr", remote.target_id, 8
        )
        relay_config = {"peers": {"peer": {"ssh": "peer-alias", "script": "/srv/peer/herdr_telegram.py"}}}
        with patch.object(handoff, "linked_terminal", return_value=remote), patch.object(
            handoff, "relay_configuration", return_value=relay_config
        ), patch.object(handoff, "relay_call", return_value={"delivery": "sent"}) as relay:
            handoff.forward_input(self.store, binding, 42, 17, "Check this.", voice=True)

        alias, request = relay.call_args.args
        self.assertEqual(alias, "peer-alias")
        self.assertEqual(request["target_id"], "t1:agent-one")
        self.assertIn("/srv/peer/herdr_telegram.py reply 42:", request["prompt"])
        self.assertIn("Check this.", request["prompt"])

    def test_explicit_herdr_voice_uses_the_linked_topic_once(self):
        binding = self.create_topic()
        with patch.object(
            handoff.voice_responses, "synthesize_voice", return_value=self.root / "speech.ogg"
        ) as speech:
            self.assertEqual(handoff.queue_voice(self.store, self.terminal, "voice-test", "Hello"), "queued")
            self.assertEqual(handoff.queue_voice(self.store, self.terminal, "voice-test", "Hello"), "queued")
        speech.assert_called_once()
        voice = self.store.connection.execute(
            "SELECT params_json FROM outbox_messages WHERE method = 'sendVoice'"
        ).fetchone()
        self.assertEqual(json.loads(voice["params_json"])["message_thread_id"], binding.message_thread_id)

    def test_long_relayed_text_keeps_the_ask_link_in_the_footer(self):
        self.create_topic()
        ref = "0123456789abcdef"
        url = f"{handoff.desk_ask_links.PORTAL}/item/{ref}"
        text = "🔔" * 3000 + " Review release-plan."
        with patch.dict(os.environ, {"DESK_ROOT": str(self.root), "XDG_CONFIG_HOME": str(self.root)}):
            result = handoff.handle_action(self.store, self.terminal, {
                "action": "text", "key": "long-message", "text": text,
                "ask_refs": {ref: "release-plan"},
            })
        rows = self.store.connection.execute(
            "SELECT params_json FROM outbox_messages WHERE operation_id GLOB 'herdr-text:*' ORDER BY message_id"
        ).fetchall()
        chunks = [json.loads(row["params_json"])["text"] for row in rows]
        self.assertGreater(result["parts"], 1)
        self.assertTrue(all(len(chunk.encode("utf-16-le")) // 2 <= 3800 for chunk in chunks))
        self.assertEqual("".join(chunks), f"{text}\n\nLinks:\n{url}")
        self.assertIn(url, chunks[-1])

    def test_requested_audio_completes_turn_once(self):
        binding = self.create_topic()
        ref = "0123456789abcdef"
        text = "The release-plan report"
        url = f"{handoff.desk_ask_links.PORTAL}/item/{ref}"
        for job, voice in ((25, True), (26, False)):
            with patch.object(handoff, "linked_terminal", return_value=self.terminal), patch.object(
                handoff, "hc"
            ) as hc:
                handoff.forward_input(self.store, binding, job, 49, "Send the report as audio.", voice=voice)
            ticket = re.search(r"reply (\d+:[a-f0-9]{32})", hc.call_args.args[-1])[1]
            with patch.object(handoff.voice_responses, "synthesize_voice",
                              return_value=self.root / "answer.ogg") as speech, patch.object(handoff.desk_ask_links, "open_refs", return_value={ref: "release-plan"}):
                with self.assertRaisesRegex(StoreError, "open Telegram turn"):
                    handoff.queue_voice(self.store, self.terminal, "report", "The report")
                handoff.queue_reply(self.store, ticket if voice else ticket + ":voice", text, self.terminal)
                handoff.queue_reply(self.store, ticket, "Sent a voice note.", self.terminal)
                speech.assert_called_once()
                self.assertEqual(speech.call_args.args[0], text)
            rows = self.store.connection.execute(
                "SELECT method, params_json FROM outbox_messages WHERE operation_id GLOB ? ORDER BY message_id",
                (f"herdr-turn:{job}:reply:*",),
            ).fetchall()
            self.assertEqual([row["method"] for row in rows], ["sendMessage", "sendVoice"])
            self.assertEqual(json.loads(rows[0]["params_json"])["text"], f"{text}\n\nLinks:\n{url}")

    def test_changed_terminal_never_receives_a_prompt(self):
        binding = self.create_topic()
        replacement = handoff.Terminal("t1", "t1:agent-two", self.root, "idle")
        with patch.object(handoff, "inspect_terminal", return_value=replacement), patch.object(
            handoff, "hc"
        ) as hc:
            with self.assertRaisesRegex(StoreError, "changed or closed"):
                handoff.forward_input(self.store, binding, 23, 41, "Check it.", voice=False)
        hc.assert_not_called()

    def test_text_turn_queues_a_text_reply(self):
        binding = self.create_topic()
        with patch.object(handoff, "inspect_terminal", return_value=self.terminal), patch.object(
            handoff, "hc"
        ) as hc:
            handoff.forward_input(self.store, binding, 28, 47, "Review this.", voice=False)
        ticket = re.search(r"reply (28:[a-f0-9]{32})", hc.call_args.args[-1])[1]
        with patch.object(handoff.voice_responses, "synthesize_voice") as speech:
            handoff.queue_reply(self.store, ticket, "Reviewed.", self.terminal)
        speech.assert_not_called()
        self.assertEqual(self.store.outbox_operation_state("herdr-turn:28:reply:text:0"), "queued")
        self.assertIsNone(self.store.outbox_operation_state("herdr-turn:28:reply:voice"))

    def test_unsafe_ask_lookup_preserves_reply_through_outbox_delivery(self):
        binding = self.create_topic()
        (self.root / "DESK.md").touch()
        asks = self.root / "ASKS"
        asks.mkdir()
        os.mkfifo(asks / "test-fifo.json")
        (asks / "test-directory.json").mkdir()
        (asks / "test-symlink.json").symlink_to("test-fifo.json")
        (asks / "test-device.json").touch()
        (asks / "test-oversize.json").write_bytes(b" " * (handoff.desk_ask_links.MAX_ASK_BYTES + 1))
        cases = [
            "ask:test-fifo", "ask:test-directory", "ask:test-symlink", "ask:test-device",
            "ask:test-oversize",
            " ".join(f"key-{i}" for i in range(handoff.desk_ask_links.MAX_FILES + 1)),
        ]
        real_fstat = os.fstat
        device_inode = (asks / "test-device.json").stat().st_ino

        def fstat(fd):
            info = real_fstat(fd)
            if info.st_ino == device_inode:
                return Mock(st_mode=stat.S_IFCHR, st_size=0)
            return info

        def timeout(signum, frame):
            raise AssertionError("Unsafe ask lookup stalled delivery")

        previous_handler = signal.signal(signal.SIGALRM, timeout)
        self.addCleanup(signal.signal, signal.SIGALRM, previous_handler)
        intro = self.store.claim_outbox("sender")
        self.store.complete_outbox(intro.message_id, "sender", {"message_id": 90})
        for job, answer in enumerate(cases, 30):
            with self.subTest(job=job), patch.object(
                handoff, "linked_terminal", return_value=self.terminal
            ), patch.object(handoff, "hc") as hc:
                handoff.forward_input(self.store, binding, job, 47, "Review this.", voice=False)
                ticket = re.search(r"reply (\d+:[a-f0-9]{32})", hc.call_args.args[-1])[1]
                signal.alarm(3)
                try:
                    with patch.dict(os.environ, {"DESK_ROOT": str(self.root),
                                                 "XDG_CONFIG_HOME": str(self.root)}), patch.object(
                        handoff.desk_ask_links.os, "fstat", side_effect=fstat
                    ), self.assertLogs("desk_ask_links", level="WARNING") as logs:
                        handoff.queue_reply(self.store, ticket, answer, self.terminal)
                    self.assertEqual(len(logs.output), 1)
                    message = self.store.claim_outbox("sender")
                    self.assertEqual(message.params["text"], answer)
                    with patch.object(telegram_control.bridge, "api_call", return_value=True) as api:
                        telegram_control.send_outbox_message(self.store, "token", message, "sender")
                    self.assertEqual(api.call_args.kwargs["text"], answer)
                    self.assertEqual(self.store.outbox_operation_state(message.operation_id), "sent")
                finally:
                    signal.alarm(0)

    def test_standalone_ask_lookup_runs_outside_the_write_transaction(self):
        self.create_topic()

        def lookup(text, refs):
            self.assertFalse(self.store.connection.in_transaction)
            return text

        with patch.object(handoff.desk_ask_links, "append_links", side_effect=lookup) as append:
            result = handoff.queue_text(self.store, self.terminal, "standalone-test", "ask:test")
        append.assert_called_once()
        self.assertEqual(result["text"], "queued")

    def photo_request(self):
        path = self.root / "kiosk.png"
        path.write_bytes(b"\x89PNG\r\n\x1a\nimage-bytes")
        return handoff.photo_request(path, "Kiosk setup", None)

    def test_photo_uses_durable_delivery_and_retries_return_the_message_link(self):
        binding = self.create_topic()
        request = self.photo_request()
        queued = handoff.handle_action(self.store, self.terminal, request)
        self.assertEqual(queued, {"photo": "queued", "url": "https://t.me/c/12345/7"})
        self.assertEqual(handoff.handle_action(self.store, self.terminal, request), queued)
        intro = self.store.claim_outbox("sender")
        self.store.complete_outbox(intro.message_id, "sender", {})
        message = self.store.claim_outbox("sender")
        self.assertEqual(message.method, "sendPhoto")
        self.assertEqual(message.params["chat_id"], binding.chat_id)
        self.assertEqual(message.params["message_thread_id"], 7)
        self.assertEqual(message.params["caption"], "Kiosk setup")
        staged = Path(message.params["__photo_file_path"])
        self.assertEqual(staged.read_bytes(), (self.root / "kiosk.png").read_bytes())
        self.assertEqual(staged.stat().st_mode & 0o777, 0o600)
        with patch.object(telegram_control.bridge, "api_call", return_value={"message_id": 91}) as api:
            telegram_control.send_outbox_message(self.store, "token", message, "sender")
        self.assertEqual(api.call_args.args[1], "sendPhoto")
        self.assertFalse(staged.exists())
        self.assertEqual(handoff.handle_action(self.store, self.terminal, request), {
            "photo": "sent", "url": "https://t.me/c/12345/7",
            "message_url": "https://t.me/c/12345/7/91",
        })
        self.assertIsNone(self.store.claim_outbox("sender"))

    def test_peer_photo_larger_than_a_text_request_routes_to_its_verified_topic(self):
        terminal = handoff.Terminal("peer/t1", "peer/t1:agent-one", self.root, "idle")
        binding = self.store.ensure_surface_binding(-10012345, "task", "Remote kiosk", "herdr", terminal.target_id, 8)
        data = b"\x89PNG\r\n\x1a\n" + bytes(handoff.RELAY_TEXT_LIMIT)
        request = {
            "action": "photo", "address": "t1", "target_id": "t1:agent-one",
            "image": base64.b64encode(data).decode("ascii"),
            "chat_id": -10099999, "message_thread_id": 50,
        }
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch(
            "sys.stdin", io.StringIO(json.dumps(request))
        ), patch.object(handoff, "peer_terminal", return_value=terminal), patch.object(
            handoff.bridge, "CONFIG_DIR", self.root
        ):
            self.assertEqual(handoff.serve_relay("peer")["photo"], "queued")
        message = self.store.claim_outbox("sender")
        self.assertEqual(message.params["chat_id"], binding.chat_id)
        self.assertEqual(message.params["message_thread_id"], binding.message_thread_id)
        self.assertEqual(Path(message.params["__photo_file_path"]).read_bytes(), data)

    def test_peer_photo_rejects_a_stale_terminal(self):
        request = dict(self.photo_request(), address="t1", target_id="t1:old-agent")
        terminal = handoff.Terminal("peer/t1", "peer/t1:agent-one", self.root, "idle")
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch(
            "sys.stdin", io.StringIO(json.dumps(request))
        ), patch.object(handoff, "peer_terminal", return_value=terminal):
            with self.assertRaisesRegex(StoreError, "linked Herdr agent changed"):
                handoff.serve_relay("peer")
        self.assertFalse((self.root / "herdr-photos").exists())

    def test_outbound_peer_posts_to_its_exact_binding_without_a_callback(self):
        identity = "t1:" + "a" * 64
        self.store.ensure_surface_binding(-10012345, "task", "Outbound", "herdr", "peer/" + identity, 8)
        request = dict(self.photo_request(), address="t1", target_id=identity)
        config = {"peers": {"peer": {"outbound_only": True, "group": "Example project"}}}
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch.object(
            handoff, "relay_configuration", return_value=config
        ), patch.object(handoff, "peer_terminal") as callback, patch.object(
            handoff.bridge, "CONFIG_DIR", self.root
        ):
            with patch("sys.stdin", io.StringIO(json.dumps(request))):
                self.assertEqual(handoff.serve_relay("peer")["photo"], "queued")
            request["target_id"] = "t1:" + "b" * 64
            with patch("sys.stdin", io.StringIO(json.dumps(request))):
                with self.assertRaisesRegex(StoreError, "Link this Herdr agent"):
                    handoff.serve_relay("peer")
        callback.assert_not_called()
        message = self.store.claim_outbox("sender")
        self.assertEqual(message.params["message_thread_id"], 8)

    def test_outbound_peer_links_only_to_its_configured_group(self):
        request = {"action": "link", "address": "t1", "target_id": "t1:" + "a" * 64}
        result = handoff.outbound_terminal("peer", request, "Example project")
        self.assertEqual(result.target_id, "peer/" + request["target_id"])
        self.assertEqual(request["group"], "Example project")
        with self.assertRaisesRegex(StoreError, "configured for this outbound Herdr peer"):
            handoff.outbound_terminal("peer", dict(request, group="Another project"), "Example project")
        with self.assertRaisesRegex(StoreError, "supports linking, posting text"):
            handoff.outbound_terminal("peer", dict(request, action="reply"), "Example project")

    def test_outbound_end_session_only_cleans_up_the_peers_exact_topic(self):
        identity = "t1:" + "a" * 64
        binding = self.store.ensure_surface_binding(-10012345, "task", "Disposable", "herdr", "peer/" + identity, 7)
        config = {"peers": {"peer": {"outbound_only": True, "group": "Example project"}}}
        request = {"action": "end-session", "address": "t1", "target_id": identity}
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch.object(
            handoff, "relay_configuration", return_value=config
        ), patch.object(handoff, "relay_call") as callback, patch.object(handoff.bridge, "CONFIG_DIR", self.root):
            with patch("sys.stdin", io.StringIO(json.dumps(request))):
                self.assertEqual(handoff.serve_relay("peer")["confirmation_id"], binding.binding_id)
            request["confirm"] = binding.binding_id
            wrong = dict(request, target_id="t1:" + "b" * 64)
            with patch("sys.stdin", io.StringIO(json.dumps(wrong))), self.assertRaises(StoreError):
                handoff.serve_relay("peer")
            with patch("sys.stdin", io.StringIO(json.dumps(request))), patch.object(
                handoff.time, "monotonic", side_effect=[0, 10]
            ):
                self.assertEqual(handoff.serve_relay("peer"), {"deletion": "queued"})
            callback.assert_not_called()

    def test_delivery_ack_without_start_signal(self):
        binding = self.create_topic()
        with patch.object(handoff, "inspect_terminal", return_value=self.terminal), patch.object(
            handoff, "hc", return_value={"started": False, "status": "idle"}
        ):
            status = handoff.forward_input(self.store, binding, 123, 12, "Check", voice=False)
        self.assertIn("Delivered", status)
        self.assertNotIn("working", status)

    def test_outbound_topic_replies_stay_on_telegram_without_an_ssh_callback(self):
        binding = self.store.ensure_surface_binding(
            -10012345, "task", "Outbound", "herdr", "peer/t1:" + "a" * 64, 7,
        )
        with patch.dict(os.environ, self.herdr_env(binding, 31, 1)), patch.object(
            on_message, "forum_is_authorized_or_prompt", return_value=True
        ), patch.object(on_message, "send_message") as send, patch.object(
            handoff, "relay_configuration", return_value={"peers": {"peer": {"outbound_only": True}}},
        ), patch.object(handoff, "relay_call") as callback:
            self.assertTrue(on_message.handle_herdr_topic({"voice": {"duration": 2}}))
        send.assert_called_once()
        self.assertIn("Open the session in Herdr", send.call_args.args[0])
        callback.assert_not_called()

    def test_unlinked_and_invalid_photos_do_not_stage_uploads(self):
        request = self.photo_request()
        with self.assertRaisesRegex(StoreError, "Link this Herdr agent"):
            handoff.handle_action(self.store, self.terminal, request)
        self.create_topic()
        for image in ("not-base64!", base64.b64encode(b"text data").decode("ascii")):
            with self.subTest(image=image), self.assertRaises((StoreError, ValueError)):
                handoff.handle_action(self.store, self.terminal, dict(request, image=image))
        self.assertFalse((self.root / "herdr-photos").exists())

    def test_revoked_topic_stops_a_queued_photo_and_removes_its_staged_file(self):
        binding = self.create_topic()
        handoff.handle_action(self.store, self.terminal, self.photo_request())
        intro = self.store.claim_outbox("sender")
        self.store.complete_outbox(intro.message_id, "sender", {})
        message = self.store.claim_outbox("sender")
        staged = Path(message.params["__photo_file_path"])
        handoff.tear_down_topic(self.store, binding)
        with patch.object(telegram_control.bridge, "api_call") as api:
            telegram_control.send_outbox_message(self.store, "token", message, "sender")
        api.assert_not_called()
        self.assertEqual(self.store.outbox_operation_state(message.operation_id), "dead")
        self.assertFalse(staged.exists())

    def test_teardown_queues_topic_deletion_and_skips_agent_provisioning(self):
        binding = self.create_topic()
        handoff.tear_down_topic(self.store, binding)
        self.assertIsNone(self.store.resolve_surface_binding(binding.chat_id, 7))
        self.assertEqual(
            self.store.outbox_operation_state(f"herdr-topic:{binding.binding_id}:delete"),
            "queued",
        )
        with patch.dict(os.environ, {
            "TELEGRAM_CONTROL_DB": str(self.store.path),
            "TELEGRAM_CHAT_ID": str(binding.chat_id),
            "TELEGRAM_MESSAGE_THREAD_ID": "7",
        }):
            self.assertTrue(on_message.handle_herdr_topic({"text": "Late message"}))
        self.assertIsNone(self.store.resolve_forum_subject(binding.chat_id, 7))

    def test_herdr_teardown_preview_does_not_delete(self):
        binding = self.create_topic()
        preview = handoff.preview_topic_teardown(self.store, self.terminal)
        self.assertEqual(preview["topic"], binding.display_name)
        self.assertEqual(preview["confirmation_id"], binding.binding_id)
        self.assertEqual(self.store.resolve_surface_binding_by_id(binding.binding_id), binding)
        self.assertIsNone(self.store.outbox_operation_state(f"herdr-topic:{binding.binding_id}:delete"))

    def test_herdr_teardown_confirmation_requires_the_same_agent(self):
        binding = self.create_topic()
        other = handoff.Terminal("t1", "t1:different-agent", self.root, "idle")
        with self.assertRaisesRegex(StoreError, "different or inactive"):
            handoff.confirm_topic_teardown(self.store, other, binding.binding_id)
        self.assertEqual(self.store.resolve_surface_binding_by_id(binding.binding_id), binding)

    def test_end_session_requires_confirmed_cleanup_before_local_kill(self):
        binding = self.create_topic()
        preview = handoff.handle_action(self.store, self.terminal, {"action": "end-session"})
        self.assertEqual(preview["confirmation_id"], binding.binding_id)
        confirm = {"action": "end-session", "confirm": binding.binding_id}
        with patch.object(handoff.time, "monotonic", side_effect=[0, 10]):
            pending = handoff.handle_action(self.store, self.terminal, confirm)
        with patch.object(handoff, "hc") as hc:
            for state in [pending, {"deletion": "dead"}, {"deletion": "leased"}]:
                self.assertEqual(handoff.finish_session_teardown(self.terminal, state)["session"], "still running")
            hc.assert_not_called()
        with self.assertRaisesRegex(StoreError, "being torn down"):
            handoff.link_topic(self.store, self.terminal, "Another topic", None)
        while (op := self.store.claim_outbox("sender")):
            self.store.complete_outbox(op.message_id, "sender", True)
        done = handoff.handle_action(self.store, self.terminal, confirm)
        replacement = handoff.Terminal("t1", "t1:replacement", self.root, "idle")
        with patch.object(handoff, "inspect_terminal", side_effect=[replacement, self.terminal]), patch.object(
            handoff, "hc", return_value={"state": "finished", "reason": "killed"}
        ) as hc:
            with self.assertRaisesRegex(StoreError, "changed or closed"):
                handoff.finish_session_teardown(self.terminal, done)
            hc.assert_not_called()
            self.assertEqual(handoff.finish_session_teardown(self.terminal, done)["session"], "ended")
            hc.assert_called_once_with("kill", "t1")

    def test_topic_only_confirmation_cannot_be_replayed_to_end_session(self):
        binding = self.create_topic()
        handoff.tear_down_topic(self.store, binding)
        with self.assertRaisesRegex(StoreError, "different or inactive"):
            handoff.confirm_topic_teardown(self.store, self.terminal, binding.binding_id, ending_session=True)

    def test_repeated_herdr_confirmation_cannot_delete_a_new_topic(self):
        binding = self.create_topic()
        self.assertEqual(
            handoff.confirm_topic_teardown(self.store, self.terminal, binding.binding_id),
            "queued",
        )
        newer = self.store.ensure_surface_binding(
            binding.chat_id, "task", "New handoff", "herdr", self.terminal.target_id, 8
        )
        self.assertEqual(
            handoff.confirm_topic_teardown(self.store, self.terminal, binding.binding_id),
            "queued",
        )
        self.assertEqual(self.store.resolve_surface_binding_by_id(newer.binding_id), newer)
        deletions = self.store.connection.execute(
            "SELECT count(*) FROM outbox_messages WHERE method = 'deleteForumTopic'"
        ).fetchone()[0]
        self.assertEqual(deletions, 1)
        intro = self.store.claim_outbox("sender")
        self.store.complete_outbox(intro.message_id, "sender", {})
        deletion = self.store.claim_outbox("sender")
        self.assertEqual(deletion.method, "deleteForumTopic")
        self.store.complete_outbox(deletion.message_id, "sender", {})
        self.assertEqual(
            handoff.confirm_topic_teardown(self.store, self.terminal, binding.binding_id),
            "sent",
        )

    def standalone_rows(self, prefix):
        return self.store.connection.execute(
            "SELECT message_id, operation_id, params_json FROM outbox_messages "
            "WHERE operation_id LIKE ? ORDER BY message_id",
            (prefix + "%",),
        ).fetchall()

    def test_standalone_text_chunks_long_text_and_posts_each_key_once(self):
        binding = self.create_topic()
        long_text = "\n\n".join(f"Step {index}: " + "plan detail " * 40 for index in range(20))
        request = {"action": "text", "key": "standalone-plan", "text": long_text}
        first = handoff.handle_action(self.store, self.terminal, request)
        self.assertEqual(first["text"], "queued")
        self.assertGreater(first["parts"], 1)
        self.assertEqual(first["url"], "https://t.me/c/12345/7")
        self.assertEqual(handoff.handle_action(self.store, self.terminal, request), first)
        rows = self.standalone_rows(f"herdr-text:{binding.binding_id}:standalone-plan:")
        self.assertEqual(len(rows), first["parts"])
        sent_text = ""
        for row in rows:
            params = json.loads(row["params_json"])
            self.assertEqual(params["message_thread_id"], 7)
            self.assertLessEqual(len(params["text"]), 4096)
            sent_text += params["text"]
        self.assertIn("Step 19", sent_text)

        intro = self.store.claim_outbox("sender")
        self.store.complete_outbox(intro.message_id, "sender", {})
        with patch.object(telegram_control.bridge, "api_call", side_effect=[
            {"message_id": 90 + index} for index in range(first["parts"])
        ]):
            for _ in range(first["parts"]):
                message = self.store.claim_outbox("sender")
                telegram_control.send_outbox_message(self.store, "token", message, "sender")
        self.assertEqual(handoff.handle_action(self.store, self.terminal, request), {
            "text": "sent", "parts": first["parts"], "url": "https://t.me/c/12345/7",
            "message_url": "https://t.me/c/12345/7/90",
        })
        self.assertIsNone(self.store.claim_outbox("sender"))

    def test_short_standalone_text_is_one_message(self):
        self.create_topic()
        result = handoff.handle_action(
            self.store, self.terminal, {"action": "text", "key": "standalone-hi", "text": "Hello"},
        )
        self.assertEqual(result["parts"], 1)

    def test_text_requires_a_link_and_a_valid_key(self):
        with self.assertRaisesRegex(StoreError, "Link this Herdr agent"):
            handoff.handle_action(self.store, self.terminal, {"action": "text", "key": "standalone-a", "text": "Hi"})
        self.create_topic()
        with self.assertRaisesRegex(StoreError, "lowercase"):
            handoff.handle_action(self.store, self.terminal, {"action": "text", "key": "Bad Key", "text": "Hi"})
        with self.assertRaisesRegex(StoreError, "characters"):
            handoff.handle_action(self.store, self.terminal, {"action": "text", "key": "standalone-a", "text": ""})

    def test_text_does_not_stand_in_for_an_open_turn_reply(self):
        binding = self.create_topic()
        with patch.object(handoff, "linked_terminal", return_value=self.terminal), patch.object(
            handoff, "hc", return_value={"started": True}
        ):
            handoff.forward_input(self.store, binding, 61, 12, "Check", voice=False)
        with self.assertRaisesRegex(StoreError, "reply command"):
            handoff.handle_action(self.store, self.terminal, {"action": "text", "key": "status", "text": "Done"})
        self.assertEqual(handoff.handle_action(
            self.store, self.terminal, {"action": "text", "key": "standalone-status", "text": "Done"},
        )["text"], "queued")

    def test_outbound_peer_text_posts_to_its_exact_binding(self):
        identity = "t1:" + "a" * 64
        self.store.ensure_surface_binding(-10012345, "task", "Outbound", "herdr", "peer/" + identity, 8)
        request = {"action": "text", "key": "standalone-plan", "text": "x" * 5000,
                   "address": "t1", "target_id": identity}
        config = {"peers": {"peer": {"outbound_only": True, "group": "Example project"}}}
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch.object(
            handoff, "relay_configuration", return_value=config
        ), patch.object(handoff, "peer_terminal") as callback, patch.object(
            handoff.bridge, "CONFIG_DIR", self.root
        ), patch("sys.stdin", io.StringIO(json.dumps(request))):
            result = handoff.serve_relay("peer")
        self.assertEqual((result["text"], result["parts"]), ("queued", 2))
        callback.assert_not_called()

    def ask(self, key="now-or-wait", options=("Now", "Wait")):
        with patch.object(handoff.bridge, "load_config", return_value={"chat_id": 12}):
            return handoff.handle_action(self.store, self.terminal, {
                "action": "ask", "key": key, "text": "Start the export now?", "options": list(options),
            })

    def test_ask_posts_owner_bound_buttons_once(self):
        binding = self.create_topic()
        self.assertEqual(self.ask()["ask"], "queued")
        self.assertEqual(self.ask()["ask"], "queued")
        rows = self.standalone_rows(f"herdr-ask:{binding.binding_id}:now-or-wait")
        self.assertEqual(len(rows), 1)
        params = json.loads(rows[0]["params_json"])
        self.assertEqual(params["text"], "Start the export now?")
        self.assertEqual([row[0]["text"] for row in params["reply_markup"]["inline_keyboard"]], ["Now", "Wait"])
        with self.assertRaisesRegex(StoreError, "2 to 5"):
            self.ask(key="one", options=("Only",))
        with self.assertRaisesRegex(StoreError, "distinct"):
            self.ask(key="dupe", options=("Same", "Same"))

    def tap(self, binding, data, update_id=900):
        update = {"update_id": update_id, "callback_query": {
            "id": "cb", "data": data, "from": {"id": 12},
            "message": {"message_id": 77, "chat": {"id": binding.chat_id}},
        }}
        environment = dict(self.herdr_env(binding, update_id, 1), TELEGRAM_MESSAGE_ID="77")
        with patch.dict(os.environ, environment), patch("sys.stdin", io.StringIO(json.dumps(update))):
            return on_message.main()

    def test_ask_answer_is_delivered_into_the_pane_and_expires_siblings(self):
        binding = self.create_topic()
        self.ask()
        params = json.loads(self.standalone_rows(f"herdr-ask:{binding.binding_id}:now-or-wait")[0]["params_json"])
        now, wait = [row[0]["callback_data"] for row in params["reply_markup"]["inline_keyboard"]]
        blocked = handoff.Terminal("t1", "t1:agent-one", self.root, "blocked")
        with patch.object(handoff, "inspect_terminal", return_value=blocked), patch.object(handoff, "hc") as hc:
            self.assertEqual(self.tap(binding, wait), handoff.bridge.HERDR_BUSY_HANDLER_EXIT)
        hc.assert_not_called()
        with patch.object(handoff, "inspect_terminal", return_value=self.terminal), patch.object(
            handoff, "hc", return_value={"started": True}
        ) as hc:
            self.assertEqual(self.tap(binding, wait), 0)
        prompt = hc.call_args.args[-1]
        self.assertIn("Start the export now?", prompt)
        self.assertIn("Wait", prompt)
        self.assertIn("reply 900:", prompt)
        with patch.object(handoff, "inspect_terminal", return_value=self.terminal), patch.object(handoff, "hc") as hc:
            self.tap(binding, now, update_id=901)
        hc.assert_not_called()
        clear = self.store.connection.execute(
            "SELECT params_json FROM outbox_messages WHERE method = 'editMessageReplyMarkup'"
        ).fetchone()
        self.assertEqual(json.loads(clear["params_json"])["reply_markup"], {"inline_keyboard": []})

    def test_ask_refuses_an_outbound_only_topic(self):
        identity = "t1:" + "a" * 64
        self.store.ensure_surface_binding(-10012345, "task", "Outbound", "herdr", "peer/" + identity, 8)
        terminal = handoff.Terminal("peer/t1", "peer/" + identity, Path("/"), "outbound-only")
        with patch.object(handoff.bridge, "load_config", return_value={"chat_id": 12}):
            with self.assertRaisesRegex(StoreError, "cannot reach"):
                handoff.handle_action(self.store, terminal, {
                    "action": "ask", "key": "q", "text": "Now?", "options": ["Now", "Wait"],
                })
        self.assertEqual(self.standalone_rows("herdr-ask:"), [])


class HerdrPruneTests(unittest.TestCase):
    """Defect 3: ended sessions close their topics; nothing is deleted."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = DurableStore(self.root / "controller.sqlite3")
        self.addCleanup(self.store.close)
        self.store.authorize_and_bind_forum_workspace(
            chat_id=-10012345, display_name="Example project", project_path=str(self.root),
        )
        self.config = {"peers": {
            "peer": {"ssh": "tc-peer", "group": "Example project"},
            "mac": {"outbound_only": True, "group": "Example project"},
        }}
        relay = patch.object(handoff, "relay_configuration", return_value=self.config)
        relay.start()
        self.addCleanup(relay.stop)

    def bind(self, target_id, thread_id):
        return self.store.ensure_surface_binding(-10012345, "task", f"Topic {thread_id}", "herdr", target_id, thread_id)

    def state(self, binding):
        return self.store.connection.execute(
            "SELECT state FROM surface_bindings WHERE binding_id = ?", (binding.binding_id,)
        ).fetchone()["state"]

    def outbox(self):
        return [
            (row["operation_id"], row["method"], json.loads(row["params_json"]))
            for row in self.store.connection.execute(
                "SELECT operation_id, method, params_json FROM outbox_messages ORDER BY message_id"
            )
        ]

    def inspect_local(self, live):
        def inspect(address, **_):
            if address not in live:
                raise StoreError(handoff.STALE_LINK)
            return handoff.Terminal(address, live[address], self.root, "idle")
        return inspect

    def test_prune_revokes_a_binding_whose_terminal_is_gone_and_keeps_a_live_one(self):
        live = self.bind("t1:alive", 7)
        gone = self.bind("t2:ended", 8)
        changed = self.bind("t3:old-process", 9)
        with patch.object(handoff, "inspect_terminal", side_effect=self.inspect_local(
            {"t1": "t1:alive", "t3": "t3:new-process"}
        )):
            result = handoff.prune_topics(self.store)
        self.assertEqual(result["revoked"], [gone.binding_id, changed.binding_id])
        self.assertEqual(self.state(live), "active")
        self.assertEqual((self.state(gone), self.state(changed)), ("revoked", "revoked"))
        operations = self.outbox()
        self.assertEqual(
            [(operation, method) for operation, method, _ in operations[:2]],
            [(f"herdr-topic:{gone.binding_id}:ended", "sendMessage"),
             (f"herdr-topic:{gone.binding_id}:close", "closeForumTopic")],
        )
        self.assertEqual(operations[0][2]["text"], "This session ended; the topic is closed.")
        self.assertEqual(operations[1][2], {"chat_id": -10012345, "message_thread_id": 8})
        self.assertNotIn("deleteForumTopic", [method for _, method, _ in operations])
        # The closing line goes out before the close.
        self.assertEqual(self.store.claim_outbox("sender").method, "sendMessage")

    def test_prune_keeps_a_binding_it_cannot_check(self):
        unreachable = self.bind("peer/t4:" + "a" * 64, 7)
        unconfigured = self.bind("gone-peer/t5:" + "b" * 64, 8)
        busy = self.bind("t6:local", 9)
        with patch.object(handoff, "relay_call", side_effect=handoff.subprocess.TimeoutExpired("ssh", 20)), \
                patch.object(handoff, "inspect_terminal",
                             side_effect=StoreError("Could not confirm the result from Herdr Core.")):
            result = handoff.prune_topics(self.store)
        self.assertEqual(result["revoked"], [])
        self.assertEqual([entry["action"] for entry in result["bindings"]], ["keep"] * 3)
        for binding in (unreachable, unconfigured, busy):
            self.assertEqual(self.state(binding), "active")
        self.assertEqual(self.outbox(), [])

    def test_prune_checks_a_peer_terminal_itself_and_scopes_to_an_address(self):
        other = self.bind("peer/t8:" + "c" * 64, 6)
        named = self.bind("peer/t9:" + "d" * 64, 7)
        with patch.object(handoff, "relay_call", side_effect=StoreError(handoff.STALE_LINK)) as call:
            result = handoff.prune_topics(self.store, address="peer/t9")
        call.assert_called_once_with("tc-peer", {"action": "inspect", "address": "t9"}, timeout=20)
        self.assertEqual(result["revoked"], [named.binding_id])
        self.assertEqual(self.state(other), "active")
        with self.assertRaisesRegex(StoreError, "tN or MACHINE/tN"):
            handoff.prune_topics(self.store, address="peer/t9; rm -rf")

    def test_prune_dry_run_writes_nothing(self):
        gone = self.bind("t2:ended", 8)
        before = self.store.connection.total_changes
        with patch.object(handoff, "inspect_terminal", side_effect=self.inspect_local({})):
            result = handoff.prune_topics(self.store, dry_run=True)
        self.assertEqual((result["would_revoke"], result["revoked"]), ([gone.binding_id], []))
        self.assertEqual(result["bindings"][0]["action"], "close")
        self.assertEqual(self.store.connection.total_changes, before)
        self.assertEqual(self.state(gone), "active")
        self.assertEqual(self.outbox(), [])

    def test_outbound_binding_is_closed_only_after_the_idle_days(self):
        quiet = self.bind("mac/t1:" + "a" * 64, 7)
        posting = self.bind("mac/t2:" + "b" * 64, 8)
        start = handoff.time.time()
        self.store.enqueue_api_call(
            f"herdr-text:{posting.binding_id}:standalone-x:0", "sendMessage",
            {"chat_id": -10012345, "message_thread_id": 8, "text": "still here"}, now=start + 6 * 86400,
        )
        with patch.object(handoff, "inspect_terminal") as inspect, patch.object(handoff, "relay_call") as call:
            early = handoff.prune_topics(self.store, now=start + 6.9 * 86400)
            self.assertEqual(early["revoked"], [])
            late = handoff.prune_topics(self.store, now=start + 7.1 * 86400)
            self.assertEqual(late["revoked"], [quiet.binding_id])
            shorter = handoff.prune_topics(self.store, now=start + 7.1 * 86400, outbound_idle_days=1)
            self.assertEqual(shorter["revoked"], [posting.binding_id])
        inspect.assert_not_called()
        call.assert_not_called()

    def serve(self, request):
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch.object(
            handoff.bridge, "CONFIG_DIR", self.root
        ), patch("sys.stdin", io.StringIO(json.dumps(request))):
            return handoff.serve_relay("mac")

    def test_unlink_from_an_outbound_peer_touches_only_its_own_binding(self):
        identity = "t1:" + "a" * 64
        own = self.bind("mac/" + identity, 7)
        sibling = self.bind("mac/t1:" + "b" * 64, 8)
        neighbour = self.bind("mac/t2:" + "c" * 64, 9)
        local = self.bind("t1:" + "a" * 64, 10)
        with patch.object(handoff, "relay_call") as call, patch.object(handoff, "inspect_terminal") as inspect:
            result = self.serve({"action": "unlink", "address": "t1", "target_id": identity})
            again = self.serve({"action": "unlink", "address": "t1", "target_id": identity})
        call.assert_not_called()
        inspect.assert_not_called()
        self.assertEqual(result, {"unlink": "closed", "revoked": [own.binding_id]})
        self.assertEqual(again, {"unlink": "not linked", "revoked": []})
        self.assertEqual(self.state(own), "revoked")
        for binding in (sibling, neighbour, local):
            self.assertEqual(self.state(binding), "active")
        self.assertEqual(
            [method for _, method, _ in self.outbox()], ["sendMessage", "closeForumTopic"]
        )
        with self.assertRaisesRegex(StoreError, "linked Herdr agent changed"):
            self.serve({"action": "unlink", "address": "t1", "target_id": "mac/../t9"})

    def test_unlink_from_a_two_way_peer_whose_session_ended_is_checked_by_the_receiver(self):
        identity = "t3:" + "e" * 64
        binding = self.bind("peer/" + identity, 7)
        request = {"action": "unlink", "address": "t3", "target_id": identity}
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch.object(
            handoff.bridge, "CONFIG_DIR", self.root
        ), patch.object(handoff, "relay_call", side_effect=StoreError(handoff.STALE_LINK)), patch(
            "sys.stdin", io.StringIO(json.dumps(request))
        ):
            result = handoff.serve_relay("peer")
        self.assertEqual(result, {"unlink": "closed", "revoked": [binding.binding_id]})

    def test_relay_ask_refs_cannot_push_reply_over_limit(self):
        terminal = handoff.Terminal("t1", "t1:" + "a" * 64, self.root, "idle", space="Synthetic")
        text = "Review release-plan. " + "🔔" * 12000
        refs = {f"{i:016x}": "release-plan" for i in range(1000)}
        with patch.object(handoff, "hub_configured", return_value=True), patch.object(
            handoff, "current_terminal_address", return_value="t1"
        ), patch.object(handoff, "inspect_terminal", return_value=terminal), patch.object(
            handoff.desk_ask_links, "open_refs", return_value=refs
        ), patch.object(handoff, "hub_call", return_value={}) as call, patch(
            "sys.argv", ["herdr-telegram", "reply", "1:" + "b" * 32]
        ), patch("sys.stdin", io.StringIO(text)), patch("sys.stdout", io.StringIO()):
            self.assertEqual(handoff.main(), 0)
        request = call.call_args.args[0]
        self.assertEqual(request["text"], text)
        self.assertLessEqual(len(json.dumps(request)), handoff.RELAY_TEXT_LIMIT)

    def test_relay_forwards_original_reply_after_unsafe_lookup(self):
        terminal = handoff.Terminal("t1", "t1:" + "a" * 64, self.root, "idle")
        (self.root / "DESK.md").touch()
        (self.root / "ASKS").mkdir()
        (self.root / "ASKS" / "test-dir.json").mkdir()
        text = "Check ask:test-dir."
        with patch.object(handoff, "hub_configured", return_value=True), patch.object(
            handoff, "current_terminal_address", return_value="t1"
        ), patch.object(handoff, "inspect_terminal", return_value=terminal), patch.object(
            handoff, "hub_call", return_value={}
        ) as call, patch.dict(os.environ, {"DESK_ROOT": str(self.root), "XDG_CONFIG_HOME": str(self.root)}), patch(
            "sys.argv", ["herdr-telegram", "reply", "1:" + "b" * 32]
        ), patch("sys.stdin", io.StringIO(text)), patch("sys.stdout", io.StringIO()), self.assertLogs(
            "desk_ask_links", level="WARNING"
        ):
            self.assertEqual(handoff.main(), 0)
        request = call.call_args.args[0]
        self.assertEqual(request["text"], text)
        self.assertIs(request["ask_refs"], False)

    def test_older_hub_refuses_unlink_with_a_clean_error(self):
        terminal = handoff.Terminal("t1", "t1:" + "a" * 64, self.root, "idle")
        # The refusals a hub at 4907789 gives, for a two-way and an outbound peer.
        refusals = [
            "Unsupported Herdr action.",
            "This outbound Herdr relay supports linking, posting text and media, and confirmed session teardown.",
        ]
        for refusal in refusals:
            stderr = io.StringIO()
            with patch.object(handoff, "relay_configuration", return_value={"hub": "tc-hub"}), patch.object(
                handoff, "current_terminal_address", return_value="t1"
            ), patch.object(handoff, "inspect_terminal", return_value=terminal), patch.object(
                handoff, "relay_call", side_effect=StoreError(refusal)
            ) as call, patch("sys.argv", ["herdr-telegram", "unlink"]), patch("sys.stderr", stderr):
                self.assertEqual(handoff.main(), 1)
            self.assertEqual(call.call_args.args[1]["action"], "unlink")
            self.assertEqual(
                stderr.getvalue().strip(),
                "Error: The Telegram hub runs an older Telegram Control without unlink. "
                "The topic stays open until the hub is updated and prunes it.",
            )

    def test_prune_command_runs_only_on_the_receiver(self):
        gone = self.bind("t2:ended", 8)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(handoff.bridge, "CONFIG_DIR", self.root), patch.object(
            handoff, "inspect_terminal", side_effect=self.inspect_local({})
        ), patch("sys.argv", ["herdr-telegram", "prune", "--dry-run"]), patch("sys.stdout", stdout):
            self.assertEqual(handoff.main(), 0)
        self.assertEqual(json.loads(stdout.getvalue())["would_revoke"], [gone.binding_id])
        with patch.object(handoff, "relay_configuration", return_value={"hub": "tc-hub"}), patch(
            "sys.argv", ["herdr-telegram", "prune"]
        ), patch("sys.stderr", stderr):
            self.assertEqual(handoff.main(), 1)
        self.assertIn("Run prune on the Telegram receiver", stderr.getvalue())
        self.assertEqual(self.state(gone), "active")


class HerdrSpaceGroupTests(unittest.TestCase):
    """Defect 1: a new link opens in the group mapped to its Herdr space."""

    SPACES = {"Tooling": "Telegram Control", "Akasha": "Scheduler 4", "Lovely": "Lovely"}
    IDENTITY = "t1:" + "a" * 64

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = DurableStore(self.root / "controller.sqlite3")
        self.addCleanup(self.store.close)
        self.chats = {}
        for chat_id, name in [(-1001, "Lovely"), (-1002, "Scheduler 4"), (-1003, "Telegram Control")]:
            path = self.root / name.replace(" ", "-").lower()
            path.mkdir()
            self.chats[name] = chat_id
            self.store.authorize_and_bind_forum_workspace(
                chat_id=chat_id, display_name=name, project_path=str(path),
            )
        self.elsewhere = self.root / "elsewhere"
        self.elsewhere.mkdir()
        self.config = {"peers": {
            "peer": {"ssh": "tc-peer", "group": "Lovely"},
            "mac": {"outbound_only": True, "group": "Lovely", "groups": ["Telegram Control"]},
        }}
        relay = patch.object(handoff, "relay_configuration", side_effect=lambda: self.config)
        relay.start()
        self.addCleanup(relay.stop)
        # git is not needed: no test path is in a repository shared with a group.
        git = patch.object(handoff, "git_common_dir", return_value=None)
        git.start()
        self.addCleanup(git.stop)

    def with_spaces(self):
        self.config = dict(self.config, spaces=dict(self.SPACES))

    def chat(self, name):
        return self.chats[name]

    def relay_link(self, peer, request, terminal=None):
        """Serve a link request; return the chat id link_topic would create the topic in."""
        chosen = {}

        def link(store, terminal, title, group, **kwargs):
            chosen["chat_id"] = handoff.select_group(
                store, terminal.cwd, group, space=terminal.space, default=kwargs.get("default_group"),
            )
            chosen["terminal"] = terminal
            raise StoreError("stop")

        request = {"action": "link", "name": "Topic", **request}
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch(
            "sys.stdin", io.StringIO(json.dumps(request))
        ), patch.object(handoff, "link_topic", side_effect=link), patch.object(
            handoff, "peer_terminal", return_value=terminal
        ), patch.object(handoff.bridge, "CONFIG_DIR", self.root):
            with self.assertRaisesRegex(StoreError, "stop"):
                handoff.serve_relay(peer)
        return chosen["chat_id"]

    def peer(self, space, cwd=None):
        return handoff.Terminal(
            "peer/t1", "peer/t1:agent-one", cwd or self.elsewhere, "idle", space,
        )

    def test_space_comes_from_the_herdr_labels(self):
        self.assertEqual(handoff.terminal_space({"space": "Akasha"}), "Akasha")
        self.assertEqual(handoff.terminal_space({"agent.space_name": "Tooling"}), "Tooling")
        self.assertEqual(handoff.terminal_space({"space": "", "agent.space_name": "Life"}), "Life")
        self.assertIsNone(handoff.terminal_space({}))
        self.assertIsNone(handoff.terminal_space({"space": 3}))

    def test_inspect_returns_the_space(self):
        row = {
            "address": "t1", "state": "live", "pid": os.getpid(), "created_ms": 1,
            "cwd": str(self.root), "status": {"app": "claude-code", "state": "idle"},
            "labels": {"space": "Akasha", "agent.space_name": "Akasha"},
        }
        with patch.object(handoff, "hc", side_effect=[row, {"core": {"id": "core-one"}}, {"text": ""}]), patch.object(
            handoff, "agent_process", return_value=os.getpid()
        ), patch.object(handoff, "provider_session_id", return_value=None), patch.dict(
            os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}
        ), patch("sys.stdin", io.StringIO(json.dumps({"action": "inspect", "address": "t1"}))):
            self.assertEqual(handoff.serve_relay(None)["space"], "Akasha")
        with patch.object(handoff, "relay_call", return_value={
            "address": "t1", "target_id": "t1:x", "cwd": "/srv", "status": "idle", "space": "Akasha",
        }):
            self.assertEqual(handoff.peer_terminal("peer", "t1").space, "Akasha")

    def test_space_akasha_maps_to_scheduler_4(self):
        self.with_spaces()
        # The peer's cwd matches the Lovely group, and the peer default is Lovely: the map wins.
        terminal = self.peer("Akasha", cwd=self.root / "lovely")
        self.assertEqual(self.relay_link("peer", {"address": "t1", "target_id": "t1:agent-one"}, terminal),
                         self.chat("Scheduler 4"))
        local = handoff.Terminal("t1", "t1:x", self.elsewhere, "idle", "Akasha")
        self.assertEqual(handoff.select_group(self.store, local.cwd, None, space=local.space),
                         self.chat("Scheduler 4"))
        # An explicit --group still wins over the map.
        self.assertEqual(
            self.relay_link("peer", {"address": "t1", "target_id": "t1:agent-one", "group": "Lovely"}, terminal),
            self.chat("Lovely"),
        )

    def test_link_topic_creates_the_topic_in_the_mapped_group(self):
        self.with_spaces()
        terminal = handoff.Terminal("t1", "t1:x", self.root / "lovely", "idle", "Akasha")
        with patch.object(handoff.bridge, "read_token", return_value="fake"), patch.object(
            handoff.bridge, "api_call", side_effect=[
                {"type": "supergroup", "is_forum": True}, {"message_thread_id": 7},
            ],
        ) as api:
            binding = handoff.link_topic(self.store, terminal, "Plates", None, default_group="Lovely")
        self.assertEqual(binding.chat_id, self.chat("Scheduler 4"))
        self.assertEqual(api.call_args_list[1].kwargs["chat_id"], self.chat("Scheduler 4"))

    def link_named(self, terminal, title, **kwargs):
        """Link a topic through link_topic; return the name Telegram was asked to create."""
        with patch.object(handoff.bridge, "read_token", return_value="fake"), patch.object(
            handoff.bridge, "api_call", side_effect=[
                {"type": "supergroup", "is_forum": True}, {"message_thread_id": 7},
            ],
        ) as api:
            binding = handoff.link_topic(self.store, terminal, title, None, default_group="Lovely", **kwargs)
        name = api.call_args_list[1].kwargs["name"]
        self.assertEqual(binding.display_name, name)
        return name, self.store.claim_outbox("sender").params["text"]

    def test_outbound_link_names_the_topic_posts_only(self):
        mac = handoff.Terminal("mac/t1", "mac/t1:" + "a" * 64, Path("/"), "outbound-only")
        name, intro = self.link_named(mac, "Plates", outbound_only=True)
        self.assertEqual(name, "Plates · mac, posts only")
        self.assertLessEqual(len(name), 128)
        # The intro still says the topic only receives posts.
        self.assertIn("receives photos and voice notes", intro)

    def test_outbound_link_truncates_a_long_name_before_the_suffix(self):
        mac = handoff.Terminal("mac/t1", "mac/t1:" + "a" * 64, Path("/"), "outbound-only")
        name, _ = self.link_named(mac, "x" * 128, outbound_only=True)
        self.assertEqual(len(name), 128)
        self.assertTrue(name.endswith(" · mac, posts only"))
        self.assertEqual(name, "x" * (128 - len(" · mac, posts only")) + " · mac, posts only")
        # An absurd peer name never pushes the base name out entirely.
        self.assertEqual(handoff.outbound_topic_name("Plates", "p" * 200), "Plates · posts only")

    def test_two_way_link_name_is_unchanged(self):
        name, intro = self.link_named(self.peer(None), "x" * 128)
        self.assertEqual(name, "x" * 128)
        self.assertIn("Send a message or a voice note", intro)

    def test_unmapped_space_falls_back_to_cwd_then_to_the_peer_default(self):
        self.with_spaces()
        in_project = self.peer("Life", cwd=self.root / "telegram-control" / "sub")
        self.assertEqual(self.relay_link("peer", {"address": "t1", "target_id": "t1:agent-one"}, in_project),
                         self.chat("Telegram Control"))
        nowhere = self.peer("Life")
        self.assertEqual(self.relay_link("peer", {"address": "t1", "target_id": "t1:agent-one"}, nowhere),
                         self.chat("Lovely"))
        # A mapped group that is not bound on the receiver falls back the same way.
        self.config["spaces"]["Life"] = "Life"
        self.assertEqual(self.relay_link("peer", {"address": "t1", "target_id": "t1:agent-one"}, nowhere),
                         self.chat("Lovely"))

    def test_outbound_peer_cannot_claim_a_group_outside_its_allow_list(self):
        self.with_spaces()
        base = {"address": "t1", "target_id": self.IDENTITY}
        # Tooling maps to Telegram Control, which is on the Mac's allow-list.
        self.assertEqual(self.relay_link("mac", dict(base, space="Tooling")), self.chat("Telegram Control"))
        # Akasha maps to Scheduler 4, which is not: the claim is ignored.
        self.assertEqual(self.relay_link("mac", dict(base, space="Akasha")), self.chat("Lovely"))
        with self.assertRaisesRegex(StoreError, "configured for this outbound Herdr peer"):
            handoff.outbound_terminal("mac", dict(base, action="link", group="Scheduler 4"), "Lovely",
                                      ["Telegram Control"])
        # A peer with only `group` keeps today's behaviour: a claim moves nothing.
        self.config["peers"]["mac"].pop("groups")
        self.assertEqual(self.relay_link("mac", dict(base, space="Tooling")), self.chat("Lovely"))
        # default_group never comes from the request.
        self.assertEqual(self.relay_link("mac", dict(base, space="Akasha", default_group="Scheduler 4")),
                         self.chat("Lovely"))

    def test_outbound_end_session_finds_a_topic_in_its_mapped_group(self):
        self.with_spaces()
        binding = self.store.ensure_surface_binding(
            self.chat("Telegram Control"), "task", "Mac topic", "herdr", "mac/" + self.IDENTITY, 9,
        )
        request = {"action": "end-session", "address": "t1", "target_id": self.IDENTITY, "space": "Tooling"}
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch(
            "sys.stdin", io.StringIO(json.dumps(request))
        ), patch.object(handoff.bridge, "CONFIG_DIR", self.root):
            self.assertEqual(handoff.serve_relay("mac")["confirmation_id"], binding.binding_id)

    def test_hub_without_spaces_behaves_exactly_as_today(self):
        # No `spaces` key: the space is ignored and the peer's group stands in for --group,
        # even when the peer's cwd matches another bound group.
        terminal = self.peer("Akasha", cwd=self.root / "telegram-control")
        self.assertEqual(self.relay_link("peer", {"address": "t1", "target_id": "t1:agent-one"}, terminal),
                         self.chat("Lovely"))
        self.assertEqual(
            self.relay_link("mac", {"address": "t1", "target_id": self.IDENTITY, "space": "Tooling"}),
            self.chat("Lovely"),
        )
        local = handoff.Terminal("t1", "t1:x", self.root / "scheduler-4", "idle", "Tooling")
        self.assertEqual(handoff.select_group(self.store, local.cwd, None, space=local.space),
                         self.chat("Scheduler 4"))
        with self.assertRaisesRegex(StoreError, "No private group matches"):
            handoff.select_group(self.store, self.elsewhere, None, space="Tooling")

    def test_peer_that_sends_no_space_behaves_as_today(self):
        self.with_spaces()
        terminal = self.peer(None, cwd=self.root / "telegram-control")
        self.assertEqual(self.relay_link("peer", {"address": "t1", "target_id": "t1:agent-one"}, terminal),
                         self.chat("Lovely"))
        self.assertEqual(self.relay_link("mac", {"address": "t1", "target_id": self.IDENTITY}),
                         self.chat("Lovely"))
        # An older peer's inspect has no space field.
        with patch.object(handoff, "relay_call", return_value={
            "address": "t1", "target_id": "t1:x", "cwd": "/srv", "status": "idle",
        }):
            self.assertIsNone(handoff.peer_terminal("peer", "t1").space)


REAL_INSPECT = handoff.inspect_terminal


class HerdrDeskGroupTests(unittest.TestCase):
    """A desk's own group (`desk_groups`) comes before the space map."""

    DESK = "/home/owner/desks/water"
    # The space tests' fixture (three bound groups, a two-way and an outbound peer), not their tests.
    SPACES = HerdrSpaceGroupTests.SPACES
    with_spaces = HerdrSpaceGroupTests.with_spaces
    chat = HerdrSpaceGroupTests.chat

    def setUp(self):
        HerdrSpaceGroupTests.setUp(self)
        self.with_spaces()
        machine = patch.object(handoff.topic_icons, "local_machine", return_value="hq-bot")
        machine.start()
        self.addCleanup(machine.stop)

    def desk_terminal(self, address="peer/t1", space="Akasha", role="lead", desk=DESK, cwd=None):
        return handoff.Terminal(
            address, f"{address}:agent-one", cwd or self.root / "lovely", "idle", space,
            desk=desk, role=role, name="Water lead",
        )

    def relay_link(self, peer, request, terminal=None):
        """As the parent's, but the stub chooses with the terminal's desk group too."""
        chosen = {}

        def link(store, terminal, title, group, **kwargs):
            chosen["chat_id"] = handoff.select_group(
                store, terminal.cwd, group, space=terminal.space, default=kwargs.get("default_group"),
                desk=handoff.desk_group(terminal),
            )
            raise StoreError("stop")

        request = {"action": "link", "name": "Topic", **request}
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch(
            "sys.stdin", io.StringIO(json.dumps(request))
        ), patch.object(handoff, "link_topic", side_effect=link), patch.object(
            handoff, "link_lead_topic", side_effect=lambda store, terminal, title, group, **kw: link(
                store, terminal, title, group, **kw)
        ), patch.object(handoff, "peer_terminal", return_value=terminal), patch.object(
            handoff.bridge, "CONFIG_DIR", self.root
        ):
            with self.assertRaisesRegex(StoreError, "stop"):
                handoff.serve_relay(peer)
        return chosen["chat_id"]

    def link_through_handle_action(self, terminal, request):
        with patch.object(handoff.bridge, "read_token", return_value="fake"), patch.object(
            handoff.bridge, "api_call", side_effect=[
                {"type": "supergroup", "is_forum": True}, {"message_thread_id": 7},
            ],
        ) as api:
            result = handoff.handle_action(
                self.store, terminal, {"action": "link", **request}, default_group="Lovely",
            )
        return api.call_args_list[1].kwargs["chat_id"], result

    def test_desk_group_comes_before_space_cwd_and_peer_default(self):
        self.config["desk_groups"] = {self.DESK: "Telegram Control"}
        request = {"address": "t1", "target_id": "t1:agent-one"}
        # Lead: space Akasha maps to Scheduler 4, cwd and peer default are Lovely; the desk wins.
        self.assertEqual(self.relay_link("peer", request, self.desk_terminal()), self.chat("Telegram Control"))
        # Any session with the desk label, not only the lead.
        self.assertEqual(self.relay_link("peer", request, self.desk_terminal(role="worker")),
                         self.chat("Telegram Control"))
        # An explicit --group still wins.
        self.assertEqual(self.relay_link("peer", dict(request, group="Lovely"), self.desk_terminal(role="worker")),
                         self.chat("Lovely"))
        # Without a desk label the space map applies, as before.
        self.assertEqual(self.relay_link("peer", request, self.desk_terminal(desk=None, role=None)),
                         self.chat("Scheduler 4"))

    def test_lead_topic_is_created_in_the_desk_group(self):
        self.config["desk_groups"] = {self.DESK: "Telegram Control"}
        chat_id, result = self.link_through_handle_action(self.desk_terminal(), {})
        self.assertEqual(chat_id, self.chat("Telegram Control"))
        self.assertTrue(result["lead"])
        self.assertNotIn("group_note", result)

    def test_machine_key_comes_before_the_bare_folder(self):
        self.config["desk_groups"] = {
            self.DESK: "Lovely", f"peer:{self.DESK}": "Telegram Control", f"hq-bot:{self.DESK}": "Scheduler 4",
        }
        self.assertEqual(handoff.desk_group(self.desk_terminal()), (f"peer:{self.DESK}", "Telegram Control"))
        # A local terminal's machine is this host's short name.
        self.assertEqual(handoff.desk_group(self.desk_terminal(address="t1")),
                         (f"hq-bot:{self.DESK}", "Scheduler 4"))
        self.assertEqual(handoff.desk_group(self.desk_terminal(address="other/t1")), (self.DESK, "Lovely"))
        self.assertIsNone(handoff.desk_group(self.desk_terminal(desk="/home/owner/desks/other")))

    def test_a_chat_id_names_the_group(self):
        self.config["desk_groups"] = {self.DESK: self.chat("Telegram Control")}
        self.assertEqual(self.relay_link("peer", {"address": "t1", "target_id": "t1:agent-one"},
                                         self.desk_terminal()), self.chat("Telegram Control"))
        self.config["desk_groups"] = {self.DESK: str(self.chat("Scheduler 4"))}
        self.assertEqual(self.relay_link("peer", {"address": "t1", "target_id": "t1:agent-one"},
                                         self.desk_terminal(space=None)), self.chat("Scheduler 4"))

    def test_unbound_desk_group_falls_back_to_the_space_and_says_so(self):
        self.config["desk_groups"] = {self.DESK: "Water"}
        chat_id, result = self.link_through_handle_action(self.desk_terminal(), {})
        self.assertEqual(chat_id, self.chat("Scheduler 4"))
        self.assertIn(f"desk_groups maps {self.DESK} to 'Water', which is not a bound group here",
                      result["group_note"])

    def test_unbound_desk_group_without_spaces_falls_back_to_cwd_then_peer_default(self):
        self.config.pop("spaces")
        self.config["desk_groups"] = {self.DESK: -999}
        request = {"address": "t1", "target_id": "t1:agent-one"}
        in_project = self.desk_terminal(cwd=self.root / "telegram-control")
        self.assertEqual(self.relay_link("peer", request, in_project), self.chat("Telegram Control"))
        self.assertEqual(self.relay_link("peer", request, self.desk_terminal(cwd=self.elsewhere)),
                         self.chat("Lovely"))

    def test_an_unmapped_desk_routes_exactly_as_before(self):
        self.config.pop("spaces")
        self.config["desk_groups"] = {"/home/owner/desks/other": "Scheduler 4"}
        # No entry for this desk and no spaces map: the peer's group stands in, cwd notwithstanding.
        terminal = self.desk_terminal(cwd=self.root / "telegram-control")
        self.assertFalse(handoff.routes_by_map(terminal))
        self.assertEqual(self.relay_link("peer", {"address": "t1", "target_id": "t1:agent-one"}, terminal),
                         self.chat("Lovely"))

    def test_bad_entries_are_reported_and_skipped_not_fatal(self):
        self.config["desk_groups"] = {
            "desks/water": "Lovely",
            "bad host:/home/owner/desks/x": "Lovely",
            "/home/owner/../etc": "Lovely",
            "/home/owner/desks/blank": " ",
            "/home/owner/desks/list": ["Lovely"],
            "/home/owner/desks/flag": True,
            f"peer:{self.DESK}": "Telegram Control",
        }
        with patch("sys.stderr", io.StringIO()) as stderr:
            entries, problems = handoff.desk_group_map()
        self.assertEqual(entries, {f"peer:{self.DESK}": "Telegram Control"})
        self.assertEqual(len(problems), 6)
        self.assertIn("herdr-relay.json: desk_groups key 'desks/water'", stderr.getvalue())
        # The good entry still routes.
        self.assertEqual(self.relay_link("peer", {"address": "t1", "target_id": "t1:agent-one"},
                                         self.desk_terminal()), self.chat("Telegram Control"))
        self.config["desk_groups"] = ["not", "a", "map"]
        with patch("sys.stderr", io.StringIO()):
            self.assertEqual(handoff.desk_group_map()[0], {})
        self.assertEqual(self.relay_link("peer", {"address": "t1", "target_id": "t1:agent-one"},
                                         self.desk_terminal()), self.chat("Scheduler 4"))

    def group_rights_api(self, token, method, **params):
        self.assertEqual(token, "fake-token")
        if method == "getMe":
            return {"id": 42}
        self.assertEqual(method, "getChatMember")
        self.assertEqual(params["user_id"], 42)
        return {
            self.chat("Lovely"): {"status": "member", "user": {"id": 42, "name": "fake-token"}},
            self.chat("Scheduler 4"): {"status": "creator"},
            self.chat("Telegram Control"): {
                "status": "administrator", "can_manage_topics": True, "can_change_info": False,
                "can_delete_messages": True,
            },
        }[params["chat_id"]]

    def test_check_groups_keeps_other_rights_when_one_lookup_fails(self):
        def api(token, method, **params):
            if params.get("chat_id") == self.chat("Lovely"):
                raise handoff.bridge.BridgeError("fake-token")
            return self.group_rights_api(token, method, **params)

        with patch.object(handoff.bridge, "read_token", return_value="fake-token"), patch.object(
            handoff.bridge, "api_call", side_effect=api
        ):
            report = handoff.check_groups(self.store)
        self.assertIsNone(report["bound_group_rights"][0]["status"])
        self.assertEqual(report["bound_group_rights"][2]["status"], "administrator")
        self.assertTrue(any("Could not read bot rights for 'Lovely'" in p for p in report["problems"]))
        self.assertNotIn("fake-token", json.dumps(report))

    def test_check_groups_reports_unknown_rights_when_bot_identity_unavailable(self):
        with patch.object(handoff.bridge, "read_token", side_effect=handoff.bridge.BridgeError("fake-token")), patch.object(
            handoff.bridge, "api_call"
        ) as api:
            report = handoff.check_groups(self.store)
        api.assert_not_called()
        self.assertEqual(len(report["bound_group_rights"]), 3)
        for row in report["bound_group_rights"]:
            self.assertIsNone(row["status"])
            self.assertIsNone(row["can_manage_topics"])
            self.assertIsNone(row["can_change_info"])
        self.assertIn("Could not identify the receiver bot; group rights unavailable.", report["problems"])
        self.assertNotIn("fake-token", json.dumps(report))

    def test_check_groups_reports_unbound_and_bad_entries(self):
        self.config["desk_groups"] = {
            self.DESK: "Telegram Control", "/home/owner/desks/hq": "HQ", "relative": "Lovely",
        }
        with patch("sys.stderr", io.StringIO()), patch.object(
            handoff.bridge, "read_token", return_value="fake-token"
        ), patch.object(handoff.bridge, "api_call", side_effect=self.group_rights_api) as api:
            report = handoff.check_groups(self.store)
        self.assertEqual(api.call_count, 4)
        self.assertEqual(report["bound_group_rights"], [
            {"group": "Lovely", "chat_id": self.chat("Lovely"), "bound": True,
             "status": "member", "can_manage_topics": None, "can_change_info": None},
            {"group": "Scheduler 4", "chat_id": self.chat("Scheduler 4"), "bound": True,
             "status": "creator", "can_manage_topics": None, "can_change_info": None},
            {"group": "Telegram Control", "chat_id": self.chat("Telegram Control"), "bound": True,
             "status": "administrator", "can_manage_topics": True, "can_change_info": False},
        ])
        self.assertNotIn("fake-token", json.dumps(report))
        self.assertEqual(report["desk_groups"][self.DESK],
                         {"group": "Telegram Control", "chat_id": self.chat("Telegram Control"), "bound": True})
        self.assertFalse(report["desk_groups"]["/home/owner/desks/hq"]["bound"])
        self.assertTrue(report["spaces"]["Akasha"]["bound"])
        self.assertEqual(len(report["problems"]), 2)
        self.assertTrue(any("'HQ': no bound group" in line for line in report["problems"]))


class HerdrLeadTopicTests(unittest.TestCase):
    """Lead topics: one durable topic per desk lead, keyed by machine and desk."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = DurableStore(self.root / "controller.sqlite3")
        self.addCleanup(self.store.close)
        for folder in ("lovely", "tc"):
            (self.root / folder).mkdir()
        self.store.authorize_and_bind_forum_workspace(
            chat_id=-1001, display_name="Lovely", project_path=str(self.root / "lovely"),
        )
        self.store.authorize_and_bind_forum_workspace(
            chat_id=-1003, display_name="Telegram Control", project_path=str(self.root / "tc"),
        )
        self.desk = self.root / "desks" / "tooling"
        self.desk.mkdir(parents=True)
        (self.desk / "DESK.md").write_text("# desk\n")
        self.config = {
            "spaces": {"Tooling": "Telegram Control"},
            "peers": {
                "peer": {"ssh": "tc-peer", "group": "Lovely"},
                "mac": {"outbound_only": True, "group": "Lovely"},
            },
        }
        relay = patch.object(handoff, "relay_configuration", side_effect=lambda: self.config)
        relay.start()
        self.addCleanup(relay.stop)
        git = patch.object(handoff, "git_common_dir", return_value=None)
        git.start()
        self.addCleanup(git.stop)
        self.live = {}
        inspect = patch.object(handoff, "inspect_terminal", side_effect=self.inspect)
        inspect.start()
        self.addCleanup(inspect.stop)
        self.threads = iter(range(7, 100))

    def inspect(self, address, **_):
        if address not in self.live:
            raise StoreError(handoff.STALE_LINK)
        return self.live[address]

    def lead(self, address, session, *, created=1, desk=None, role="lead", name="tooling-lead"):
        terminal = handoff.Terminal(
            address, f"{address}:{session}", self.root, "idle", "Tooling",
            desk=str(desk or self.desk), role=role, name=name, created_ms=created,
        )
        self.live[address] = terminal
        return terminal

    def end(self, terminal):
        self.live.pop(terminal.address, None)

    def link(self, terminal, request=None):
        with patch.object(handoff.bridge, "read_token", return_value="fake"), patch.object(
            handoff.bridge, "api_call", side_effect=lambda token, method, **params: (
                {"type": "supergroup", "is_forum": True} if method == "getChat"
                else {"message_thread_id": next(self.threads)}
            ),
        ) as api:
            result = handoff.handle_action(self.store, terminal, {"action": "link", **(request or {})})
        return result, [call.args[1] for call in api.call_args_list]

    def binding(self, binding_id):
        return self.store.resolve_surface_binding_by_id(binding_id)

    def lead_binding_id(self):
        return next(iter(handoff.lead_states(self.store)))

    def texts(self):
        return [
            json.loads(row["params_json"]).get("text", row["method"])
            for row in self.store.connection.execute(
                "SELECT method, params_json FROM outbox_messages ORDER BY message_id"
            )
        ]

    def test_desk_labels_come_from_herdr_and_the_peer_inspect(self):
        labels = {"desk": "/home/u/desks/tooling", "role": "lead", "where": "Tooling / tooling-lead"}
        self.assertEqual(
            handoff.desk_labels({"created_ms": 5}, labels),
            {"desk": "/home/u/desks/tooling", "role": "lead", "name": "tooling-lead", "created_ms": 5},
        )
        self.assertEqual(handoff.desk_labels({"name": "own"}, labels)["name"], "own")
        for bad in ("relative/desk", "/home/u/../etc", "/a\nb", 3):
            self.assertIsNone(handoff.desk_labels({}, {"desk": bad})["desk"])
        self.assertIsNone(handoff.desk_labels({}, {"role": "Lead; rm"})["role"])
        row = {
            "address": "t1", "state": "live", "pid": os.getpid(), "created_ms": 9, "name": "tooling-lead",
            "cwd": str(self.root), "status": {"app": "claude-code", "state": "idle"},
            "labels": {"space": "Tooling", "desk": str(self.desk), "role": "lead"},
        }
        with patch.object(handoff, "inspect_terminal", REAL_INSPECT), patch.object(
            handoff, "hc", side_effect=[row, {"core": {"id": "core-one"}}, {"text": ""}]
        ), patch.object(
            handoff, "agent_process", return_value=os.getpid()
        ), patch.object(handoff, "provider_session_id", return_value=None), patch.dict(
            os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}
        ), patch("sys.stdin", io.StringIO(json.dumps({"action": "inspect", "address": "t1"}))):
            answer = handoff.serve_relay(None)
        self.assertEqual(
            {key: answer[key] for key in ("desk", "role", "name", "created_ms")},
            {"desk": str(self.desk), "role": "lead", "name": "tooling-lead", "created_ms": 9},
        )
        with patch.object(handoff, "relay_call", return_value={**answer, "target_id": "t1:x"}):
            peer = handoff.peer_terminal("peer", "t1")
        self.assertEqual((peer.desk, peer.role, peer.created_ms), (str(self.desk), "lead", 9))
        self.assertEqual(handoff.lead_key(peer), f"herdr-lead:peer:{self.desk}")
        # An older peer's inspect carries no desk labels: an ordinary session.
        with patch.object(
            handoff, "relay_call", return_value={"address": "t1", "target_id": "t1:x", "cwd": "/", "status": "idle"}
        ):
            self.assertFalse(handoff.is_lead(handoff.peer_terminal("peer", "t1")))

    def test_a_lead_link_finds_or_creates_the_desks_topic_in_its_spaces_group(self):
        first = self.lead("t1", "one")
        result, methods = self.link(first)
        self.assertEqual(methods, ["getChat", "createForumTopic"])
        self.assertTrue(result["lead"])
        binding = self.binding(self.lead_binding_id())
        # Named after the desk, never the session.
        self.assertEqual((binding.chat_id, binding.display_name), (-1003, "tooling lead"))
        self.assertIn("lead topic of the desk", self.texts()[0])
        state = handoff.read_state(self.store, f"herdr-lead::{self.desk}")
        self.assertEqual(state, {"binding_id": binding.binding_id, "machine": "", "desk": str(self.desk),
                                 "lead": "tooling-lead"})
        again, methods = self.link(first)
        self.assertEqual((methods, again["topic"]), ([], "tooling lead"))
        # Another desk's lead gets its own topic.
        other_desk = self.root / "desks" / "hq"
        other = self.lead("t2", "two", desk=other_desk, name="hq-lead-renew")
        _, methods = self.link(other)
        self.assertEqual(methods, ["getChat", "createForumTopic"])
        self.assertEqual(len(handoff.lead_states(self.store)), 2)
        self.assertEqual(self.binding(max(handoff.lead_states(self.store))).display_name, "hq lead")

    def test_a_new_lead_session_takes_over_the_topic_after_restart_resume_or_clear(self):
        old = self.lead("t1", "one", created=1)
        self.link(old)
        binding_id = self.lead_binding_id()
        self.end(old)
        # A resumed session in the same terminal is a new process: a new target id.
        renewed = self.lead("t1", "resumed", created=2)
        result, methods = self.link(renewed)
        self.assertEqual(methods, [])
        moved = self.binding(binding_id)
        self.assertEqual((moved.state, moved.target_id), ("active", "t1:resumed"))
        self.assertEqual(handoff.find_linked_topic(self.store, renewed).binding_id, binding_id)
        self.assertIn("lead session is now Herdr terminal t1", self.texts()[-1])
        # A renewal in a new terminal while the old one still runs: the newer one takes it.
        newest = self.lead("t9", "renewal", created=3)
        self.link(newest)
        self.assertEqual(self.binding(binding_id).target_id, "t9:renewal")
        # The older, still-running session cannot take it back.
        with self.assertRaisesRegex(StoreError, "newer lead session of this desk"):
            self.link(renewed)
        self.assertEqual(self.binding(binding_id).target_id, "t9:renewal")
        self.assertEqual(len(handoff.lead_states(self.store)), 1)

    def rename(self, terminal, name, *, lead=False):
        """The receiver's rename: it reads no token and calls no API; the outbox sender edits the topic."""
        request = {"action": "rename", "name": name, **({"lead": True} if lead else {})}
        with patch.object(handoff.bridge, "read_token", side_effect=AssertionError("token read")), patch.object(
            handoff.bridge, "api_call", side_effect=AssertionError("direct Telegram call"),
        ):
            return handoff.handle_action(self.store, terminal, request)

    def edits(self):
        return [
            json.loads(row["params_json"])
            for row in self.store.connection.execute(
                "SELECT params_json FROM outbox_messages WHERE method = 'editForumTopic' ORDER BY message_id"
            )
        ]

    def test_rename_queues_the_edit_and_records_the_name_together(self):
        old = self.lead("t1", "one", created=1, name="tooling-lead-renew")
        self.link(old)
        binding = self.binding(self.lead_binding_id())
        result = self.rename(old, "  tooling   lead ", lead=True)
        self.assertEqual((result["topic"], result["rename"]), ("tooling lead", "done"))
        # Already named so: nothing is queued.
        self.assertEqual(self.edits(), [])
        self.rename(old, "Tooling, the desk", lead=True)
        scope = {"chat_id": binding.chat_id, "message_thread_id": binding.message_thread_id}
        self.assertEqual(self.edits(), [{**scope, "name": "Tooling, the desk"}])
        self.assertEqual(self.binding(binding.binding_id).display_name, "Tooling, the desk")
        # Back and forth: each rename is its own edit, delivered in order.
        self.rename(old, "tooling lead", lead=True)
        self.rename(old, "Tooling, the desk", lead=True)
        self.assertEqual([edit["name"] for edit in self.edits()],
                         ["Tooling, the desk", "tooling lead", "Tooling, the desk"])
        # The name stays with the desk's topic when the next lead takes it over.
        self.end(old)
        renewed = self.lead("t2", "two", created=2, name="tooling-lead-renew-2")
        self.assertEqual(self.link(renewed)[0]["topic"], "Tooling, the desk")
        for bad in ("", "   ", "x" * 129):
            with self.assertRaisesRegex(StoreError, "1 to 128"):
                self.rename(renewed, bad, lead=True)

    def test_a_control_byte_is_refused_before_anything_is_queued_or_recorded(self):
        old = self.lead("t1", "one", created=1)
        self.link(old)
        binding = self.binding(self.lead_binding_id())
        for bad in ("tool\x01ing", "\x1b[31mred", "lead\x7f", "x\x9by", "a\x00b"):
            with self.assertRaisesRegex(StoreError, "control character"), patch.object(
                handoff.bridge, "api_call", side_effect=AssertionError("direct Telegram call"),
            ):
                self.rename(old, bad, lead=True)
            with self.assertRaisesRegex(StoreError, "control character"):
                handoff.topic_name(bad)
        self.assertEqual(self.edits(), [])
        self.assertEqual(self.binding(binding.binding_id).display_name, "tooling lead")
        # Whitespace controls are folded into single spaces, as before.
        self.assertEqual(handoff.topic_name("tooling\tlead\n"), "tooling lead")

    def test_rename_lead_touches_only_the_desks_recorded_lead_topic(self):
        old = self.lead("t1", "one", created=1)
        self.link(old)
        lead_id = self.lead_binding_id()
        # A newer lead session that holds an ordinary topic of its own (linked before it was labelled lead).
        new = self.lead("t2", "two", created=2)
        with patch.object(handoff.bridge, "read_token", return_value="fake"), patch.object(
            handoff.bridge, "api_call", side_effect=lambda token, method, **params: (
                {"type": "supergroup", "is_forum": True} if method == "getChat"
                else {"message_thread_id": next(self.threads)}
            ),
        ):
            scratch = handoff.link_topic(self.store, new, "scratch", None)
        with self.assertRaisesRegex(StoreError, "does not hold the desk's lead topic.*link --lead"):
            self.rename(new, "tooling lead", lead=True)
        self.assertEqual(self.binding(scratch.binding_id).display_name, "scratch")
        self.assertEqual(self.binding(lead_id).display_name, "tooling lead")
        self.assertEqual(self.edits(), [])
        # Without --lead the session's own topic is the one renamed.
        self.rename(new, "scratch two")
        self.assertEqual(self.binding(scratch.binding_id).display_name, "scratch two")
        self.assertEqual(self.binding(lead_id).display_name, "tooling lead")
        # A session that is not a desk lead cannot ask for the lead topic.
        worker = self.lead("t3", "three", role="worker")
        with self.assertRaisesRegex(StoreError, "not a desk lead"):
            self.rename(worker, "x", lead=True)
        # The holder renames the lead topic itself.
        self.rename(old, "Tooling HQ", lead=True)
        self.assertEqual(self.binding(lead_id).display_name, "Tooling HQ")

    def test_a_takeover_between_read_and_write_refuses_the_old_holders_rename(self):
        old = self.lead("t1", "one", created=1)
        self.link(old)
        lead_id = self.lead_binding_id()
        renewed = self.lead("t2", "two", created=2)
        for lookup, lead in (("active_lead_binding", True), ("find_linked_topic", False)):
            holder, taker = (old, renewed) if lead else (renewed, old)
            original = getattr(handoff, lookup)
            self.live[taker.address] = taker
            raced = []

            def stale_read(store, terminal, original=original, holder=holder, taker=taker, raced=raced):
                # The holder reads its binding; the takeover commits before its write.
                seen = original(store, terminal)
                if terminal is holder and not raced:
                    raced.append(True)
                    self.end(holder)
                    self.link(taker)
                    self.assertEqual(self.binding(lead_id).target_id, taker.target_id)
                return seen

            with patch.object(handoff, lookup, side_effect=stale_read):
                with self.assertRaisesRegex(StoreError, "Another session took over this topic"):
                    self.rename(holder, f"stale {lookup}", lead=lead)
            self.assertEqual(self.binding(lead_id).display_name, "tooling lead")
            self.assertEqual(self.edits(), [])
            # The new holder can still rename it.
            self.rename(taker, f"tooling lead {lookup}", lead=True)
            self.assertEqual(self.binding(lead_id).display_name, f"tooling lead {lookup}")
            self.rename(taker, "tooling lead", lead=True)
            self.store.connection.execute("DELETE FROM outbox_messages WHERE method = 'editForumTopic'")
            self.store.connection.commit()

    def test_rename_needs_the_session_to_hold_the_topic(self):
        old = self.lead("t1", "one", created=1)
        self.link(old)
        # A new lead that has not taken the topic over is told how.
        new = self.lead("t2", "two", created=2)
        with self.assertRaisesRegex(StoreError, "link --lead first"):
            self.rename(new, "tooling lead")
        worker = self.lead("t3", "three", role="worker")
        with self.assertRaisesRegex(StoreError, "No Telegram topic is linked to this session.$"):
            self.rename(worker, "x")
        outbound = handoff.Terminal("mac/t4", "mac/t4:x", Path("/"), "outbound-only")
        with self.assertRaisesRegex(StoreError, "outbound-only"):
            handoff.handle_action(self.store, outbound, {"action": "rename", "name": "x"}, outbound_only=True)
        self.assertEqual(self.binding(self.lead_binding_id()).display_name, "tooling lead")

    def test_cli_rename_defaults_a_lead_to_its_desk_name(self):
        self.lead("t1", "one", created=1, name="tooling-lead-renew")
        code, out, err, call = self.run_cli(["rename", "--lead", "--terminal", "t1"], config={"hub": "tc-hub"})
        self.assertEqual((code, err), (0, ""))
        sent = call.call_args.args[1]
        # The hub is told it is the lead topic, so it renames that topic and no other.
        self.assertEqual((sent["action"], sent["name"], sent["lead"]), ("rename", "tooling lead", True))
        # Without --name a lead's rename is always the lead topic's.
        self.run_cli(["rename", "--terminal", "t1", "--lead"], config={"hub": "tc-hub"})
        # A control byte stops at the CLI: the hub is never asked.
        call.reset_mock()
        code, out, err, call = self.run_cli(["rename", "--lead", "--terminal", "t1", "--name", "a\x01b"],
                                            config={"hub": "tc-hub"})
        self.assertEqual(code, 1)
        self.assertIn("control character", err)
        call.assert_not_called()
        # An older hub has no rename: said plainly.
        with patch.object(handoff, "hub_call", side_effect=StoreError("Unsupported Herdr action.")):
            code, out, err, _ = self.run_cli(["rename", "--lead", "--terminal", "t1", "--name", "x"],
                                             config={"hub": "tc-hub"})
        self.assertEqual(code, 1)
        self.assertIn("older Telegram Control without rename", err)
        # Without a hub the CLI writes the store itself, and still reads no token.
        lead = self.live["t1"]
        self.link(lead)
        code, out, err, _ = self.run_cli(["rename", "--lead", "--terminal", "t1", "--name", "Tooling HQ"],
                                         config={}, read_token=AssertionError("token read"))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["topic"], "Tooling HQ")
        self.assertEqual(self.binding(self.lead_binding_id()).display_name, "Tooling HQ")
        self.assertEqual(self.store.connection.execute(
            "SELECT COUNT(*) FROM outbox_messages WHERE method = 'editForumTopic'").fetchone()[0], 1)
        self.lead("t2", "w", role="worker", created=2)
        for argv, message in (
            (["rename", "--lead", "--terminal", "t2"], "not a desk lead"),
            (["rename", "--terminal", "t1", "--name", "x"], "only for the lead-topic actions"),
        ):
            code, out, err, _ = self.run_cli(argv)
            self.assertEqual(code, 1, argv)
            self.assertIn(message, err, argv)

    def test_handover_moves_the_binding_after_checking_both_terminals(self):
        old = self.lead("t1", "one", created=1)
        # A topic linked before lead topics existed: an ordinary binding.
        self.store.ensure_surface_binding(-1003, "task", "Tooling lead", "herdr", old.target_id, 5)
        new = self.lead("t2", "two", created=2)
        result = handoff.handle_action(self.store, new, {"action": "handover", "previous": "t1"})
        self.assertEqual((result["handover"], result["topic"]), ("moved", "Tooling lead"))
        binding_id = self.lead_binding_id()
        self.assertEqual(self.binding(binding_id).target_id, "t2:two")
        # A worker of the same desk cannot take a lead topic.
        worker = self.lead("t3", "three", role="worker", created=3)
        with self.assertRaisesRegex(StoreError, "Only a desk lead"):
            handoff.handle_action(self.store, worker, {"action": "handover", "previous": "t2"})
        # An ordinary topic of a session that is not this desk's lead is refused.
        stranger = self.lead("t4", "four", desk=self.root / "desks" / "other", created=4)
        self.store.ensure_surface_binding(-1003, "task", "Other", "herdr", stranger.target_id, 6)
        latest = self.lead("t5", "five", created=5)
        with self.assertRaisesRegex(StoreError, "lead topic is 'Tooling lead'"):
            handoff.handle_action(self.store, latest, {"action": "handover", "previous": "t4"})
        self.store.connection.execute("DELETE FROM controller_state WHERE key GLOB 'herdr-lead:*'")
        with self.assertRaisesRegex(StoreError, "not a lead of this desk"):
            handoff.handle_action(self.store, latest, {"action": "handover", "previous": "t4"})
        # An ended session cannot be checked, so an ordinary topic is not taken from it.
        self.end(stranger)
        with self.assertRaisesRegex(StoreError, "ended, so it cannot be checked"):
            handoff.handle_action(self.store, latest, {"action": "handover", "previous": "t4"})
        for bad in ("t5", "../t1", None):
            with self.assertRaises(StoreError):
                handoff.handle_action(self.store, latest, {"action": "handover", "previous": bad})

    def test_unlink_by_a_lead_keeps_the_topic_and_by_others_closes_it(self):
        lead = self.lead("t1", "one")
        self.link(lead)
        binding_id = self.lead_binding_id()
        result = handoff.handle_action(self.store, lead, {"action": "unlink"})
        self.assertEqual((result["unlink"], result["kept"]), ("kept", [binding_id]))
        self.assertEqual(self.binding(binding_id).state, "active")
        worker = handoff.Terminal("t2", "t2:w", self.root, "idle", "Tooling", desk=str(self.desk), role="worker")
        self.live["t2"] = worker
        self.link(worker, {"name": "Worker"})
        closed = handoff.handle_action(self.store, worker, {"action": "unlink"})
        self.assertEqual(closed["unlink"], "closed")
        self.assertNotIn("kept", closed)

    def test_prune_skips_a_lead_topic_while_its_desk_exists(self):
        lead = self.lead("t1", "one")
        self.link(lead)
        binding_id = self.lead_binding_id()
        self.end(lead)
        kept = handoff.prune_topics(self.store)
        self.assertEqual(kept["revoked"], [])
        self.assertEqual(kept["bindings"][0]["reason"], "lead topic; the desk exists")
        (self.desk / "DESK.md").unlink()
        closed = handoff.prune_topics(self.store)
        self.assertEqual(closed["revoked"], [binding_id])
        self.assertIsNone(self.binding(binding_id))  # only active bindings resolve
        self.assertEqual(self.store.connection.execute(
            "SELECT state FROM surface_bindings WHERE binding_id = ?", (binding_id,)).fetchone()["state"], "revoked")
        # The desk's next lead gets a new topic once the old one was closed.
        (self.desk / "DESK.md").write_text("# desk\n")
        _, methods = self.link(self.lead("t2", "two", created=2))
        self.assertEqual(methods, ["getChat", "createForumTopic"])

    def test_prune_asks_the_peer_whether_a_remote_desk_exists(self):
        binding = self.store.ensure_surface_binding(-1001, "task", "lovely-lead", "herdr", "peer/t3:" + "a" * 64, 9)
        self.store.connection.execute(
            "INSERT INTO controller_state (key, value, updated_at) VALUES (?, ?, 0)",
            ("herdr-lead:peer:/home/ubuntu/desks/lovely/lovely", json.dumps(
                {"binding_id": binding.binding_id, "machine": "peer",
                 "desk": "/home/ubuntu/desks/lovely/lovely", "lead": "lovely-lead"})),
        )
        with patch.object(handoff, "relay_call", return_value={"exists": True}) as call:
            self.assertEqual(handoff.prune_topics(self.store)["revoked"], [])
        call.assert_called_once_with(
            "tc-peer", {"action": "desk", "desk": "/home/ubuntu/desks/lovely/lovely"}, timeout=20,
        )
        # An older peer refuses the question, or the peer is unreachable: keep.
        for failure in (StoreError("Run this from an agent in a local Herdr terminal."),
                        handoff.subprocess.TimeoutExpired("ssh", 20)):
            with patch.object(handoff, "relay_call", side_effect=failure):
                result = handoff.prune_topics(self.store)
            self.assertEqual(result["revoked"], [])
            self.assertEqual(result["bindings"][0]["reason"], "lead topic; the desk could not be checked")
        with patch.object(handoff, "relay_call", return_value={"exists": False}):
            self.assertEqual(handoff.prune_topics(self.store)["revoked"], [binding.binding_id])

    def test_relay_answers_whether_a_desk_exists_and_nothing_else(self):
        def ask(desk):
            with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch(
                "sys.stdin", io.StringIO(json.dumps({"action": "desk", "desk": desk}))
            ):
                return handoff.serve_relay(None)
        self.assertEqual(ask(str(self.desk)), {"exists": True})
        self.assertEqual(ask(str(self.root)), {"exists": False})
        for bad in ("relative", f"{self.desk}/../tooling", None):
            with self.assertRaisesRegex(StoreError, "absolute folder"):
                ask(bad)

    def test_a_two_way_peer_lead_is_keyed_by_its_machine(self):
        terminal = handoff.Terminal(
            "peer/t3", "peer/t3:" + "b" * 64, Path("/home/ubuntu/lovely"), "idle", "Tooling",
            desk="/home/ubuntu/desks/lovely/lovely", role="lead", name="lovely-lead", created_ms=1,
        )
        request = {"action": "link", "address": "t3", "target_id": "t3:" + "b" * 64, "name": "lovely-lead"}
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch(
            "sys.stdin", io.StringIO(json.dumps(request))
        ), patch.object(handoff, "peer_terminal", return_value=terminal), patch.object(
            handoff.bridge, "CONFIG_DIR", self.root
        ), patch.object(handoff.bridge, "read_token", return_value="fake"), patch.object(
            handoff.bridge, "api_call", side_effect=[{"type": "supergroup", "is_forum": True}, {"message_thread_id": 7}],
        ):
            result = handoff.serve_relay("peer")
        self.assertTrue(result["lead"])
        state = handoff.read_state(self.store, "herdr-lead:peer:/home/ubuntu/desks/lovely/lovely")
        self.assertEqual(state["machine"], "peer")

    def test_outbound_and_non_lead_sessions_cannot_claim_a_lead_topic(self):
        mac = handoff.Terminal("mac/t1", "mac/t1:" + "a" * 64, Path("/"), "outbound-only")
        with self.assertRaisesRegex(StoreError, "can only post"):
            handoff.handle_action(self.store, mac, {"action": "link", "name": "x", "lead": True}, outbound_only=True)
        with self.assertRaisesRegex(StoreError, "Lead topics need a host"):
            handoff.handle_action(self.store, mac, {"action": "handover", "previous": "t2"}, outbound_only=True)
        with self.assertRaisesRegex(StoreError, "supports linking"):
            handoff.outbound_terminal("mac", {"action": "handover", "address": "t1", "target_id": "t1:" + "a" * 64},
                                      "Lovely")
        worker = self.lead("t2", "w", role="worker")
        with self.assertRaisesRegex(StoreError, "not a desk lead"):
            handoff.handle_action(self.store, worker, {"action": "link", "name": "x", "lead": True})
        self.assertEqual(handoff.lead_states(self.store), {})

    def test_cli_names_a_lead_topic_and_refuses_lead_for_others(self):
        lead = self.lead("t1", "one")
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(handoff, "relay_configuration", return_value={"hub": "tc-hub"}), patch.object(
            handoff, "current_terminal_address", return_value="t1"
        ), patch.object(handoff, "relay_call", return_value={"topic": "tooling-lead", "url": "u"}) as call, patch(
            "sys.argv", ["herdr-telegram", "link", "--lead"]
        ), patch("sys.stdout", stdout):
            self.assertEqual(handoff.main(), 0)
        sent = call.call_args.args[1]
        self.assertEqual((sent["name"], sent["lead"], sent["target_id"]), ("tooling lead", True, lead.target_id))
        # An older hub links an ordinary topic; the agent is told.
        self.assertIn("ordinary topic", json.loads(stdout.getvalue())["note"])
        self.lead("t2", "w", role="worker")
        for argv, message in (
            (["herdr-telegram", "link", "--lead"], "not a desk lead"),
            (["herdr-telegram", "link"], "Pass --name"),
            (["herdr-telegram", "handover", "--from", "t1"], "Only a desk lead"),
        ):
            stderr = io.StringIO()
            with patch.object(handoff, "relay_configuration", return_value={"hub": "tc-hub"}), patch.object(
                handoff, "current_terminal_address", return_value="t2"
            ), patch.object(handoff, "relay_call") as call, patch("sys.argv", argv), patch("sys.stderr", stderr):
                self.assertEqual(handoff.main(), 1)
            call.assert_not_called()
            self.assertIn(message, stderr.getvalue())

    def run_cli(self, argv, *, config=None, config_dir=None, read_token=None):
        """main() with the caller outside any agent: current_terminal_address must not be asked."""
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(handoff, "relay_configuration", return_value=config if config is not None else self.config
                          ), patch.object(handoff.bridge, "CONFIG_DIR", config_dir or self.root), patch.object(
            handoff, "current_terminal_address", side_effect=AssertionError("ancestry path used")
        ), patch.object(handoff, "relay_call", return_value={"topic": "tooling-lead", "url": "u", "lead": True}
                        ) as call, patch.object(
            handoff.bridge, "read_token", return_value="fake", side_effect=read_token,
        ), patch.object(
            handoff.bridge, "api_call", side_effect=lambda token, method, **params: (
                {"type": "supergroup", "is_forum": True} if method == "getChat"
                else {"message_thread_id": next(self.threads)}
            ),
        ), patch("sys.argv", ["herdr-telegram", *argv]), patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            code = handoff.main()
        return code, stdout.getvalue(), stderr.getvalue(), call

    def test_explicit_lead_link_and_handover_skip_the_agent_ancestry_check(self):
        lead = self.lead("t1", "one", created=1)
        calls = []
        real = self.inspect

        def inspect(address, **options):
            calls.append((address, options))
            return real(address)

        with patch.object(handoff, "inspect_terminal", side_effect=inspect):
            code, out, err, call = self.run_cli(["link", "--lead", "--terminal", "t1"], config={"hub": "tc-hub"})
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(calls, [("t1", {"same_user": True})])
            sent = call.call_args.args[1]
            self.assertEqual((sent["lead"], sent["target_id"], sent["name"]), (True, lead.target_id, "tooling lead"))
            self.assertNotIn("terminal", sent)
            # Locally the receiver links the lead topic itself.
            code, out, err, _ = self.run_cli(["link", "--lead", "--terminal", "t1"])
            self.assertEqual((code, err), (0, ""))
            self.assertTrue(json.loads(out)["lead"])
            binding_id = self.lead_binding_id()
            new = self.lead("t2", "two", created=2)
            calls.clear()
            code, out, err, _ = self.run_cli(["handover", "--from", "t1", "--to", "t2"])
            self.assertEqual((code, err), (0, ""))
            # The caller inspects the new lead; the receiver then checks the holder itself.
            self.assertEqual(calls, [("t2", {"same_user": True}), ("t1", {})])
            self.assertEqual(json.loads(out)["handover"], "moved")
            self.assertEqual(self.binding(binding_id).target_id, new.target_id)

    def test_explicit_path_still_checks_desk_labels_and_is_refused_elsewhere(self):
        self.lead("t1", "one", created=1)
        self.assertEqual(self.run_cli(["link", "--lead", "--terminal", "t1"])[0], 0)
        self.lead("t2", "w", role="worker", created=2)
        self.lead("t3", "three", desk=self.root / "desks" / "other", created=3)
        self.store.ensure_surface_binding(-1003, "task", "Other", "herdr", "t3:three", 6)
        self.lead("t4", "four", created=4)
        for argv, message in (
            (["link", "--lead", "--terminal", "t2"], "not a desk lead"),
            (["handover", "--from", "t1", "--to", "t2"], "Only a desk lead"),
            # t4 is a lead of this desk; t3's topic belongs to another desk.
            (["handover", "--from", "t3", "--to", "t4"], "lead topic is"),
            (["link", "--terminal", "t1", "--name", "x"], "only for the lead-topic actions"),
            (["text", "--key", "k", "--terminal", "t1"], "only for the lead-topic actions"),
            (["unlink", "--terminal", "t1"], "only for the lead-topic actions"),
            (["reply", "abc", "--terminal", "t1"], "only for the lead-topic actions"),
            (["teardown", "--terminal", "t1"], "only for the lead-topic actions"),
            (["link", "--lead", "--terminal", "../t1"], "Name the terminal"),
        ):
            code, out, err, call = self.run_cli(argv)
            self.assertEqual(code, 1, argv)
            self.assertIn(message, err, argv)
        # Another desk's lead taking over this desk's topic: the receiver's own check refuses it.
        self.store.connection.execute("DELETE FROM controller_state WHERE key GLOB 'herdr-lead:*'")
        code, out, err, _ = self.run_cli(["handover", "--from", "t1", "--to", "t3"])
        self.assertEqual(code, 1)
        self.assertIn("not a lead of this desk", err)

    def test_lead_actions_do_nothing_on_a_host_without_telegram(self):
        empty = self.root / "no-telegram"
        with patch.object(handoff, "inspect_terminal", side_effect=AssertionError("inspected")):
            for argv in (["link", "--lead", "--terminal", "t1"], ["link", "--lead"],
                         ["handover", "--from", "t1", "--to", "t2"], ["handover", "--from", "t1"]):
                code, out, err, call = self.run_cli(argv, config_dir=empty)
                self.assertEqual((code, out, err), (0, handoff.NOT_CONFIGURED + "\n", ""), argv)
                call.assert_not_called()
            # Anything else still needs Telegram and still refuses --terminal.
            code, _, err, _ = self.run_cli(["unlink", "--terminal", "t1"], config_dir=empty)
            self.assertEqual(code, 1)
            self.assertIn("only for the lead-topic actions", err)

    def test_same_user_check_on_the_terminals_processes(self):
        self.assertTrue(handoff.same_user_processes(os.getpid(), os.getppid()))
        with patch.object(handoff.subprocess, "check_output", return_value=f"{os.getuid() + 1}\n{os.getuid()}\n"):
            self.assertFalse(handoff.same_user_processes(1, 2))
        with patch.object(handoff.subprocess, "check_output", return_value=f"{os.getuid()}\n"):
            self.assertFalse(handoff.same_user_processes(1, 2))  # one process is gone
        row = {
            "address": "t1", "state": "live", "pid": os.getpid(), "created_ms": 9,
            "cwd": str(self.root), "status": {"app": "claude-code", "state": "idle"}, "labels": {},
        }
        with patch.object(handoff, "hc", return_value=row), patch.object(
            handoff, "agent_process", return_value=os.getpid()
        ) as agent, patch.object(handoff, "same_user_processes", return_value=False):
            with self.assertRaisesRegex(StoreError, "does not run as this user"):
                REAL_INSPECT("t1", same_user=True)
        self.assertIsNone(agent.call_args.kwargs["caller"])
