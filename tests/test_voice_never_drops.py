"""A voice note the receiver cannot transcribe is kept, explained and delivered later.

The incident: the hub moved to a machine without the speech runtime, the
transcriber raised FileNotFoundError, the inbox job died after five tries and
the owner saw only "Processing stopped". These tests hold the replacement
behavior in place, and the health checks that would have named the gap first.
"""

import argparse
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

import herdr_telegram as handoff
import on_message
import speech_runtime
import telegram_bridge as bridge
import telegram_control
from durable_store import DurableStore


MISSING_MODEL = [speech_runtime.Missing("speech model", "/speech/encoder.int8.onnx")]
WAITING_TEXT = (
    "I couldn't transcribe this voice note yet: the speech model is missing on hq-bot. "
    "I'll retry automatically every few minutes; there's nothing to resend."
)


def make_runtime(speech_dir: Path) -> Path:
    """Lay out a complete fake runtime and return a usable ffmpeg path."""
    for relative in ("venv/bin/python", "venv/bin/piper", "ffmpeg"):
        path = speech_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
    for name in speech_runtime.PARAKEET_FILES + speech_runtime.PIPER_VOICE_FILES:
        (speech_dir / name).write_text("x")
    return speech_dir / "ffmpeg"


class SpeechRuntimeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.speech = Path(directory.name) / "speech"

    def test_names_every_missing_piece_and_says_it_plainly(self):
        missing = speech_runtime.transcription_missing(self.speech, self.speech / "ffmpeg")
        self.assertEqual(
            [piece.label for piece in missing],
            ["speech Python environment", "speech model", "ffmpeg"],
        )
        self.assertIn(str(self.speech / "venv/bin/python"), str(missing[0]))
        self.assertEqual(
            speech_runtime.plain_reason(MISSING_MODEL, "hq-bot"),
            "the speech model is missing on hq-bot",
        )
        report = speech_runtime.report(self.speech, self.speech / "ffmpeg")
        self.assertFalse(report["ok"])
        self.assertEqual(report["voice_notes"], "cannot transcribe")
        self.assertTrue(any("voice.onnx" in piece for piece in report["missing"]))

    def test_complete_runtime_is_healthy(self):
        ffmpeg = make_runtime(self.speech)
        self.assertEqual(speech_runtime.transcription_missing(self.speech, ffmpeg), [])
        self.assertTrue(speech_runtime.report(self.speech, ffmpeg)["ok"])


class HealthSurfaceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.speech = self.root / "speech"

    def test_status_on_a_linux_receiver_is_unhealthy_and_names_the_gap(self):
        output = io.StringIO()
        with patch.object(telegram_control.helper_paths, "IS_LINUX", True), patch.object(
            speech_runtime, "linux_speech_dir", return_value=self.speech
        ), patch.object(telegram_control.bridge, "launchctl", side_effect=FileNotFoundError), patch(
            "sys.stdout", output
        ):
            telegram_control.status_command(argparse.Namespace(db=self.root / "c.sqlite3"))
        status = json.loads(output.getvalue())
        self.assertFalse(status["healthy"])
        self.assertFalse(status["speech_runtime"]["ok"])
        self.assertTrue(
            any("venv/bin/python" in piece for piece in status["speech_runtime"]["missing"])
        )
        self.assertTrue(any("speech" in problem for problem in status["problems"]))

    def test_doctor_on_linux_names_the_missing_speech_runtime(self):
        errors = io.StringIO()
        with patch.object(telegram_control.sys, "platform", "linux"), patch.object(
            speech_runtime, "linux_speech_dir", return_value=self.speech
        ), patch.object(telegram_control.bridge, "load_config", side_effect=bridge.BridgeError("x")), patch.object(
            telegram_control.bridge, "read_token", side_effect=bridge.BridgeError("y")
        ), patch("sys.stdout", io.StringIO()), patch("sys.stderr", errors):
            with self.assertRaises(telegram_control.StoreError):
                telegram_control.doctor_command(argparse.Namespace(db=self.root / "c.sqlite3"))
        self.assertIn("speech Python environment", errors.getvalue())

    def test_startup_logs_a_missing_speech_runtime(self):
        output = io.StringIO()
        with patch.object(telegram_control.helper_paths, "IS_LINUX", True), patch.object(
            speech_runtime, "linux_speech_dir", return_value=self.speech
        ), patch("sys.stdout", output):
            self.assertFalse(telegram_control.check_speech_runtime_at_startup())
        event = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual(event["kind"], "speech_runtime_unhealthy")
        self.assertTrue(any("venv/bin/python" in piece for piece in event["missing"]))

    def test_host_check_fails_a_receiver_without_the_speech_runtime(self):
        spec = importlib.util.spec_from_file_location(
            "herdr_host_speech", Path(__file__).resolve().parents[1] / "deploy/herdr-host.py"
        )
        herdr_host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(herdr_host)
        home = self.root / "home"
        info = {"checkout": "x", "tools": {"hc": True}, "skills": {"ok": True},
                "speech": speech_runtime.report(speech_runtime.linux_speech_dir(home), home / "none")}
        errors = io.StringIO()
        with patch.object(herdr_host, "check", return_value=info), patch.object(
            sys, "argv", ["herdr-host.py", "check", "--home", str(home)]
        ), patch("sys.stdout", io.StringIO()), patch("sys.stderr", errors):
            self.assertEqual(herdr_host.main(), 5)
        self.assertIn("speech Python environment", errors.getvalue())
        with patch.object(herdr_host.sys, "platform", "linux"):  # a Mac receiver is not checked
            self.assertFalse(herdr_host.speech_findings(home, receiver=True)["ok"])
            self.assertIsNone(herdr_host.speech_findings(home, receiver=False))


class HerdrVoiceWaitsForSpeechTests(unittest.TestCase):
    """The incident's exact path: a voice note in a linked Herdr lead topic."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = DurableStore(self.root / "controller.sqlite3")
        self.addCleanup(self.store.close)
        self.store.authorize_and_bind_forum_workspace(
            chat_id=-10012345, display_name="HQ", project_path=str(self.root)
        )
        self.terminal = handoff.Terminal("t1", "t1:lead", self.root, "idle")
        with patch.object(handoff.bridge, "read_token", return_value="fake"), patch.object(
            handoff.bridge, "api_call",
            side_effect=[{"type": "supergroup", "is_forum": True}, {"message_thread_id": 7}],
        ):
            self.binding = handoff.link_topic(self.store, self.terminal, "HQ", None)
        self.update = {
            "update_id": 900,
            "message": {
                "message_id": 61,
                "date": 1796514360,  # 2026-12-05 23:46:00 UTC
                "chat": {"id": self.binding.chat_id, "type": "supergroup"},
                "message_thread_id": 7,
                "from": {"id": 12},
                "voice": {"file_id": "voice-file", "file_size": 2048, "duration": 12},
            },
        }
        self.store.ingest_update(self.update)
        self.job = self.store.claim_job("worker")
        self.downloads = []

    def env(self, attempt):
        return {
            "TELEGRAM_CONTROL_DB": str(self.store.path),
            "TELEGRAM_CONTROL_JOB_ID": str(self.job.job_id),
            "TELEGRAM_CONTROL_JOB_ATTEMPT": str(attempt),
            # The worker that runs this handler retries a waiting voice note.
            "TELEGRAM_CONTROL_SPEECH_WAIT": "1",
            "TELEGRAM_CHAT_ID": str(self.binding.chat_id),
            "TELEGRAM_CHAT_TYPE": "supergroup",
            "TELEGRAM_MESSAGE_THREAD_ID": "7",
            "TELEGRAM_FROM_ID": "12",
        }

    def fake_download(self, file_id, destination, max_bytes):
        self.downloads.append(file_id)
        Path(destination).write_bytes(b"OggS-audio")

    def run_handler(self, attempt, **patches):
        with patch.dict(os.environ, self.env(attempt)), patch.object(
            on_message, "send_message"
        ) as send, patch.object(on_message.helper_paths, "IS_LINUX", True), patch.object(
            on_message.bridge, "download_telegram_file", side_effect=self.fake_download
        ), patch.object(speech_runtime, "machine_name", return_value="hq-bot"), patch.object(
            handoff, "inspect_terminal", return_value=self.terminal
        ), patch.object(handoff, "hc", return_value={"started": True}) as hc, patch(
            "sys.stdin", io.StringIO(json.dumps(self.update))
        ), patch.object(
            speech_runtime, "transcription_missing",
            return_value=patches.get("missing", MISSING_MODEL),
        ), patch.object(
            on_message, "convert_to_wav",
            side_effect=patches.get("convert", FileNotFoundError("venv/bin/python") if patches.get("missing", MISSING_MODEL) else None),
        ), patch.object(
            on_message, "transcribe_wav",
            **(
                {"side_effect": patches["transcribe"]}
                if "transcribe" in patches
                else {"return_value": patches.get("transcript", "")}
            ),
        ):
            code = on_message.main()
        return code, hc, send

    def drain_outbox(self):
        sent = []
        while True:
            item = self.store.claim_outbox("sender")
            if item is None:
                return sent
            sent.append(item)
            self.store.complete_outbox(item.message_id, "sender", {"message_id": 500 + item.message_id})

    def test_missing_runtime_keeps_the_note_explains_once_and_tells_the_lead(self):
        code, hc, send = self.run_handler(1)
        self.assertEqual(code, bridge.SPEECH_WAITING_HANDLER_EXIT)
        send.assert_not_called()

        # The lead hears about it right away, with the note's length and time.
        hc.assert_called_once()
        note = hc.call_args.args[-1]
        self.assertIn("12-second voice note", note)
        self.assertIn("23:46 UTC", note)
        self.assertIn("the speech model is missing on hq-bot", note)

        # The audio is kept and the job records where.
        payload = json.loads(self.store.connection.execute(
            "SELECT payload_json FROM inbox_jobs WHERE job_id = ?", (self.job.job_id,)
        ).fetchone()[0])
        kept = Path(payload["kept_voice_path"])
        self.assertEqual(kept.read_bytes(), b"OggS-audio")

        # The topic gets the plain reason once, in place of the receipt.
        texts = [item.params.get("text", "") for item in self.drain_outbox()]
        texts += [item.params.get("text", "") for item in self.drain_outbox()]
        self.assertEqual([text for text in texts if WAITING_TEXT in text], [WAITING_TEXT])
        self.assertFalse(any("Processing stopped" in text for text in texts))

        # A later retry while still broken is quiet and does not download again.
        code, hc, _ = self.run_handler(2)
        self.assertEqual(code, bridge.SPEECH_WAITING_HANDLER_EXIT)
        hc.assert_not_called()
        self.assertEqual(self.drain_outbox(), [])
        self.assertEqual(self.downloads, ["voice-file"])

        # Once the runtime is back the transcript reaches the lead, from the kept audio.
        code, hc, _ = self.run_handler(3, missing=[], transcript="Ship the hub fix.")
        self.assertEqual(code, 0)
        hc.assert_called_once()
        self.assertTrue(hc.call_args.args[-1].startswith("Ship the hub fix.\n\n"))
        self.assertEqual(self.downloads, ["voice-file"])
        self.assertFalse(kept.exists())

    def test_any_transcription_crash_waits_instead_of_stopping(self):
        code, hc, _ = self.run_handler(
            1, missing=[], convert=FileNotFoundError("venv/bin/python")
        )
        self.assertEqual(code, bridge.SPEECH_WAITING_HANDLER_EXIT)
        hc.assert_called_once()
        self.assertIn("transcription failed on hq-bot", hc.call_args.args[-1])
        texts = [item.params.get("text", "") for item in self.drain_outbox()]
        texts += [item.params.get("text", "") for item in self.drain_outbox()]
        self.assertTrue(any("I couldn't transcribe this voice note" in text for text in texts))


class WorkerKeepsWaitingJobsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = DurableStore(Path(directory.name) / "controller.sqlite3")
        self.addCleanup(self.store.close)

    def test_a_job_waiting_for_speech_is_retried_not_killed_after_five_tries(self):
        self.store.ingest_update({"update_id": 5, "message": {
            "message_id": 1, "chat": {"id": 123, "type": "private"}, "from": {"id": 123},
            "voice": {"file_id": "f", "file_size": 10, "duration": 3},
        }}, now=100)
        now = 100.0
        with patch.object(
            telegram_control.bridge, "process_update",
            side_effect=bridge.SpeechWaitingHandlerError("waiting for the speech runtime"),
        ):
            for _ in range(12):
                job = self.store.claim_job("worker", now=now)
                self.assertIsNotNone(job)
                telegram_control.process_inbox_job(self.store, {}, job, "worker")
                row = self.store.connection.execute(
                    "SELECT state, available_at, updated_at FROM inbox_jobs WHERE job_id = ?",
                    (job.job_id,),
                ).fetchone()
                self.assertEqual(row["state"], "queued")
                self.assertLessEqual(row["available_at"] - row["updated_at"], 300)
                now = row["available_at"] + 1
        self.assertEqual(self.store.status_counts()["outbox"], {})

    def test_a_week_of_real_retries_ends_in_one_clear_give_up(self):
        # The real attempt limit, not one patched down: past attempt 1024 an
        # uncapped 60 * 2 ** (attempts - 1) overflows a float and the work
        # daemon crashed in fail_job, so the give-up never fired.
        self.store.ingest_update({"update_id": 5, "message": {
            "message_id": 1, "chat": {"id": 123, "type": "private"}, "from": {"id": 123},
            "voice": {"file_id": "f", "file_size": 10, "duration": 3},
        }}, now=100)
        now = 100.0
        with patch.object(
            telegram_control.bridge, "process_update",
            side_effect=bridge.SpeechWaitingHandlerError("waiting for the speech runtime"),
        ), patch("sys.stdout", io.StringIO()):
            for attempt in range(1, telegram_control.SPEECH_WAIT_MAX_ATTEMPTS + 1):
                job = self.store.claim_job("worker", now=now)
                self.assertEqual(job.attempts, attempt)
                telegram_control.process_inbox_job(self.store, {}, job, "worker")
                row = self.store.connection.execute(
                    "SELECT state, available_at, updated_at FROM inbox_jobs WHERE job_id = ?",
                    (job.job_id,),
                ).fetchone()
                if attempt < telegram_control.SPEECH_WAIT_MAX_ATTEMPTS:
                    self.assertEqual(row["state"], "queued")
                    self.assertLessEqual(row["available_at"] - row["updated_at"], 300)
                    now = row["available_at"]
        self.assertEqual(row["state"], "dead")
        self.assertGreater(now - 100.0, 6.9 * 86400)
        failure = self.store.claim_outbox("sender")
        self.assertIn("after a week of retries", failure.params["text"])
        self.assertIn("telegram_control.py retry inbox", failure.params["text"])


class GenericVoiceWaitTests(unittest.TestCase):
    """Outside Herdr topics the owner still gets the reason once."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = DurableStore(Path(directory.name) / "controller.sqlite3")
        self.addCleanup(self.store.close)

    def test_waiting_voice_in_an_agent_topic_replies_once_with_the_reason(self):
        update = {"update_id": 6, "message": {
            "message_id": 44, "chat": {"id": 123, "type": "private"}, "from": {"id": 123},
            "voice": {"file_id": "f", "file_size": 10, "duration": 3},
        }}
        environment = {
            "TELEGRAM_CONTROL_DB": str(self.store.path),
            "TELEGRAM_CONTROL_JOB_ID": "77",
            "TELEGRAM_CHAT_ID": "123",
            "TELEGRAM_CHAT_TYPE": "private",
            "TELEGRAM_MESSAGE_THREAD_ID": "",
            "TELEGRAM_FROM_ID": "123",
            "TELEGRAM_FROM_USERNAME": "owner",
            "TELEGRAM_CONTROL_SETTINGS_JSON": json.dumps({"control_agent": {"enabled": True}}),
        }
        waiting = on_message.VoiceWaiting("the speech model is missing on hq-bot")
        for _ in range(2):
            with patch.dict(os.environ, environment, clear=True), patch(
                "sys.stdin", io.StringIO(json.dumps(update))
            ), patch.object(on_message, "forum_is_authorized_or_prompt", return_value=True), patch.object(
                on_message, "handle_voice", side_effect=waiting
            ), patch.object(on_message, "send_message") as send:
                self.assertEqual(on_message.main(), bridge.SPEECH_WAITING_HANDLER_EXIT)
            send.assert_not_called()
        notice = self.store.claim_outbox("sender")
        self.assertEqual(notice.params["text"], WAITING_TEXT)
        self.assertEqual(notice.params["reply_parameters"]["message_id"], 44)
        self.assertIsNone(self.store.claim_outbox("sender"))


if __name__ == "__main__":
    unittest.main()
