from tests import live_manager_guard  # noqa: F401
import base64
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import herdr_telegram as handoff
import on_message
from durable_store import DurableStore, StoreError


JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-data"
PNG = b"\x89PNG\r\n\x1a\n" + b"png-data"
REFUSAL = "Send text, a voice note or an image to this Herdr topic."


class HerdrInboundImageTests(unittest.TestCase):
    """An image sent in a Herdr-linked topic reaches the agent as a file."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = DurableStore(self.root / "controller.sqlite3")
        self.addCleanup(self.store.close)
        self.store.authorize_and_bind_forum_workspace(
            chat_id=-10012345, display_name="Example project", project_path=str(self.root),
        )
        self.terminal = handoff.Terminal("t1", "t1:agent-one", self.root, "idle")
        self.binding = self.store.ensure_surface_binding(
            -10012345, "task", "Example", "herdr", self.terminal.target_id, 7,
        )
        self.remote = handoff.Terminal("peer/t1", "peer/t1:agent-one", self.root, "idle")
        (self.root / "config").mkdir()
        self.downloads = {"photo-large": JPEG, "png-file": PNG, "second": JPEG + b"2", "pdf": b"%PDF-1.7"}

    def send(self, message, *, job_id, binding=None, relay=None, status="idle", exit_code=0):
        """Run one Telegram update through the handler; return (prompts, notices)."""
        binding = binding or self.binding
        environment = {
            "TELEGRAM_CONTROL_DB": str(self.store.path),
            "TELEGRAM_CONTROL_JOB_ID": str(job_id),
            "TELEGRAM_CONTROL_JOB_ATTEMPT": "1",
            "TELEGRAM_CHAT_ID": str(binding.chat_id),
            "TELEGRAM_CHAT_TYPE": "supergroup",
            "TELEGRAM_MESSAGE_THREAD_ID": str(binding.message_thread_id),
            "TELEGRAM_FROM_ID": "12",
        }
        notices = []

        def download(file_id, destination, max_bytes):
            destination.write_bytes(self.downloads[file_id])

        relay_config = {"peers": {"peer": {"ssh": "peer-alias", "script": "/srv/peer/herdr_telegram.py"}}}
        with patch.dict(os.environ, environment), patch.object(
            on_message, "forum_is_authorized_or_prompt", return_value=True
        ), patch.object(
            on_message, "send_message", side_effect=lambda text, **_: notices.append(text)
        ), patch.object(
            on_message.bridge, "download_telegram_file", side_effect=download
        ), patch.object(handoff.helper_paths, "CONFIG_DIR", self.root / "config"), patch.object(
            handoff, "inspect_terminal",
            return_value=handoff.Terminal("t1", self.terminal.target_id, self.root, status),
        ), patch.object(
            handoff, "peer_terminal", return_value=self.remote
        ), patch.object(handoff, "relay_configuration", return_value=relay_config), patch.object(
            handoff, "relay_call", side_effect=relay
        ), patch.object(handoff, "hc", return_value={"started": True}) as hc, patch(
            "sys.stdin", io.StringIO(json.dumps({"message": message}))
        ):
            self.assertEqual(on_message.main(), exit_code)
        return [call.args[-1] for call in hc.call_args_list], notices

    def photo(self, message_id, file_id="photo-large", **extra):
        return {"message_id": message_id, "photo": [
            {"file_id": "thumb", "file_size": 10, "width": 90, "height": 90},
            {"file_id": file_id, "file_size": 900, "width": 900, "height": 900},
        ], **extra}

    def image_path(self, prompt):
        return Path(re.search(r"^(/\S+)$", prompt, re.MULTILINE)[1])

    def test_photo_with_caption_reaches_the_local_agent_as_a_readable_file(self):
        prompts, notices = self.send(self.photo(60, caption="What is wrong here?"), job_id=42)

        self.assertEqual(notices, [])
        self.assertEqual(len(prompts), 1)
        self.assertEqual(self.image_path(prompts[0]).read_bytes(), JPEG)
        self.assertIn("What is wrong here?", prompts[0])
        self.assertRegex(prompts[0], r"reply 42:[a-f0-9]{32}")
        receipt = self.store.claim_outbox("sender")
        self.assertEqual(receipt.operation_id, "herdr-turn:42:receipt")

    def test_image_sent_as_a_document_without_a_caption_is_delivered(self):
        document = {"file_id": "png-file", "file_unique_id": "u1", "file_name": "Screen shot.png",
                    "mime_type": "image/png", "file_size": 16}
        prompts, notices = self.send({"message_id": 61, "document": document}, job_id=43)

        self.assertEqual(notices, [])
        self.assertEqual(self.image_path(prompts[0]).read_bytes(), PNG)

    def test_documents_that_are_not_images_are_refused(self):
        named_pdf = {"file_id": "pdf", "file_name": "report.pdf", "mime_type": "application/pdf"}
        disguised = {"file_id": "pdf", "file_name": "report.png", "mime_type": "image/png"}
        too_large = {"file_id": "png-file", "mime_type": "image/png", "file_size": 10_000_001}
        for job_id, document in enumerate((named_pdf, disguised, too_large), 44):
            with self.subTest(document=document):
                prompts, notices = self.send({"message_id": 62, "document": document}, job_id=job_id)
                self.assertEqual(prompts, [])
        self.assertEqual(self.send({"message_id": 62, "document": named_pdf}, job_id=50)[1], [REFUSAL])
        self.assertEqual(self.send({"message_id": 63, "sticker": {}}, job_id=51)[1], [REFUSAL])
        self.assertEqual(
            self.send({"message_id": 64, "document": too_large}, job_id=52)[1],
            ["Send an image of up to 10 MB to this Herdr topic."],
        )
        failed = handoff.read_state(self.store, "herdr-voice-pending:45:4")
        self.assertIn("PNG or JPEG", failed["params"]["text"])

    def test_photo_for_a_peer_session_is_staged_on_that_host_before_delivery(self):
        binding = self.store.ensure_surface_binding(
            -10012345, "task", "Remote", "herdr", self.remote.target_id, 8,
        )
        requests = []

        def relay(alias, request, **_):
            requests.append((alias, request))
            if request["action"] == "stage-image":
                return {"path": "/peer/home/herdr-inbound/abc.jpg"}
            return {"delivery": "sent"}

        prompts, notices = self.send(
            self.photo(64, caption="From the peer topic"), job_id=52, binding=binding, relay=relay,
        )

        self.assertEqual((prompts, notices), ([], []))
        (stage_alias, stage), (deliver_alias, deliver) = requests
        self.assertEqual((stage_alias, deliver_alias), ("peer-alias", "peer-alias"))
        self.assertEqual(base64.b64decode(stage["image"]), JPEG)
        self.assertEqual(deliver["action"], "deliver")
        self.assertIn("/peer/home/herdr-inbound/abc.jpg", deliver["prompt"])
        self.assertIn("From the peer topic", deliver["prompt"])

        def peer_down(alias, request, **_):
            raise StoreError("The Herdr relay did not respond.")

        self.send(self.photo(64, caption="From the peer topic"), job_id=52, binding=binding, relay=peer_down)
        self.assertIsNone(handoff.read_state(self.store, "herdr-voice-pending:52:4"))

    def test_peer_stages_an_image_privately_and_refuses_anything_else(self):
        def serve(request):
            with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch.object(
                handoff.helper_paths, "CONFIG_DIR", self.root
            ), patch("sys.stdin", io.StringIO(json.dumps(request))):
                return handoff.serve_relay(None)

        large = b"\x89PNG\r\n\x1a\n" + bytes(handoff.RELAY_TEXT_LIMIT)
        for data in (JPEG, large):
            staged = Path(serve({"action": "stage-image", "image": base64.b64encode(data).decode()})["path"])
            self.assertEqual(staged.read_bytes(), data)
            self.assertEqual(staged.stat().st_mode & 0o777, 0o600)
            self.assertEqual(staged.parent.stat().st_mode & 0o777, 0o700)
        for image in ("not-base64!", base64.b64encode(b"%PDF-1.7").decode()):
            with self.subTest(image=image), self.assertRaises((StoreError, ValueError)):
                serve({"action": "stage-image", "image": image})
        with self.assertRaisesRegex(StoreError, "size limit"):
            serve({"action": "deliver", "address": "t1", "prompt": "x" * (handoff.RELAY_TEXT_LIMIT + 1)})

    def test_album_is_one_turn_with_every_image_delivered(self):
        first, _ = self.send(self.photo(70, caption="Compare these", media_group_id="g1"), job_id=53)
        second, notices = self.send(self.photo(71, file_id="second", media_group_id="g1"), job_id=54)
        retried, _ = self.send(self.photo(70, caption="Compare these", media_group_id="g1"), job_id=53)

        self.assertEqual((notices, retried), ([], []))
        self.assertIn("Compare these", first[0])
        self.assertRegex(first[0], r"reply 53:[a-f0-9]{32}")
        self.assertEqual(self.image_path(second[0]).read_bytes(), JPEG + b"2")
        self.assertNotEqual(self.image_path(first[0]), self.image_path(second[0]))
        self.assertIn("Answer once for the whole album", second[0])
        ticket = re.search(r"reply (53:[a-f0-9]{32})", first[0])[1]
        handoff.queue_reply(self.store, ticket, "They match.", self.terminal)
        handoff.require_standalone_key(self.store, self.binding, "status")

    def test_album_image_delivered_as_the_reply_goes_out_can_still_be_answered(self):
        first, _ = self.send(self.photo(76, media_group_id="g4"), job_id=59)
        follow_up, _ = self.send(self.photo(77, file_id="second", media_group_id="g4"), job_id=60)
        handoff.queue_reply(
            self.store, re.search(r"reply (59:[a-f0-9]{32})", first[0])[1], "One image so far.", self.terminal,
        )

        ticket = re.search(r"reply (60:[a-f0-9]{32})", follow_up[0])[1]
        handoff.queue_reply(self.store, ticket, "And the second one.", self.terminal)
        answered = handoff.read_state(self.store, "herdr-voice-pending:60:5")
        self.assertEqual(answered["params"]["text"], "And the second one.")

    def test_album_image_refused_as_busy_does_not_keep_the_reply_ticket(self):
        busy = handoff.bridge.HERDR_BUSY_HANDLER_EXIT
        album = {"media_group_id": "g2"}
        refused, _ = self.send(self.photo(72, caption="Two shots", **album), job_id=55, status="blocked", exit_code=busy)
        overtaking, _ = self.send(self.photo(73, file_id="second", **album), job_id=56)
        retried, _ = self.send(self.photo(72, caption="Two shots", **album), job_id=55)

        self.assertEqual(refused, [])
        self.assertRegex(overtaking[0], r"reply 56:[a-f0-9]{32}")
        self.assertIn("Answer once for the whole album", retried[0])
        self.assertIn("Two shots", retried[0])

    def test_album_image_arriving_after_the_reply_opens_its_own_turn(self):
        first, _ = self.send(self.photo(74, media_group_id="g3"), job_id=57)
        ticket = re.search(r"reply (57:[a-f0-9]{32})", first[0])[1]
        handoff.queue_reply(self.store, ticket, "Looks fine.", self.terminal)
        late, _ = self.send(self.photo(75, file_id="second", media_group_id="g3"), job_id=58)

        self.assertRegex(late[0], r"reply 58:[a-f0-9]{32}")


if __name__ == "__main__":
    unittest.main()
