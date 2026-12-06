"""A voice note survives its transcriber being killed and a machine out of memory.

The incident, 2026-12-05: a 4:23 voice note's transcriber grew to 3.4 GB on an
8 GB host, the kernel's out-of-memory killer took it, systemd stopped the whole
service with it, and the receipt said "Transcribing…" for forty minutes while
the job waited out its lease. These tests drive the real transcriber
subprocess path with a stand-in transcriber that can be killed, and a memory
probe that reports a full machine.
"""

import errno
import io
import importlib.util
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import herdr_telegram as handoff
import on_message
import speech_runtime
import telegram_bridge as bridge
import telegram_control
from durable_store import DurableStore
from test_voice_never_drops import HerdrVoiceWaitsForSpeechTests

ROOT = Path(__file__).resolve().parents[1]
REAL_TRANSCRIBE_WAV = on_message.transcribe_wav
REAL_CONVERT_TO_WAV = on_message.convert_to_wav

# A stand-in for the speech runtime's Python: it records that it started, then
# either prints a transcript or sleeps until the test kills it.
FAKE_TRANSCRIBER = """#!/bin/sh
echo $$ > "{state}/started"
if [ -f "{state}/hang" ]; then
  rm "{state}/hang"
  exec sleep 60
fi
echo "Ship the hub fix."
"""


def load_transcriber():
    spec = importlib.util.spec_from_file_location("linux_transcribe", ROOT / "linux_transcribe.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DurableHerdrVoiceTests(HerdrVoiceWaitsForSpeechTests):
    """The Herdr lead-topic path, with the transcriber run as a real process."""

    # Reuse the fixture, not the tests: those run in their own module.
    test_missing_runtime_keeps_the_note_explains_once_and_tells_the_lead = None
    test_any_transcription_crash_waits_instead_of_stopping = None

    def setUp(self):
        super().setUp()
        self.speech = self.root / "speech"
        (self.speech / "venv/bin").mkdir(parents=True)
        self.state = self.root / "state"
        self.state.mkdir()
        python = self.speech / "venv/bin/python"
        python.write_text(FAKE_TRANSCRIBER.format(state=self.state))
        python.chmod(0o755)
        self.free_mb = 6000

    def run_real_transcriber(self, attempt):
        def fake_convert(source, destination):
            Path(destination).write_bytes(b"RIFF-wav")

        with patch.object(
            on_message.helper_paths, "SPEECH_RUNTIME_DIR", self.speech, create=True  # Linux-only name
        ), patch.object(
            speech_runtime, "available_memory_mb", side_effect=lambda: self.free_mb
        ), patch.object(speech_runtime, "MEMORY_WAIT_SECONDS", 0.2), patch.object(
            speech_runtime, "POLL_SECONDS", 0.05
        ):
            return self.run_handler(
                attempt, missing=[], convert=fake_convert, transcribe=REAL_TRANSCRIBE_WAV
            )

    def receipt_texts(self):
        texts = [item.params.get("text", "") for item in self.drain_outbox()]
        texts += [item.params.get("text", "") for item in self.drain_outbox()]
        return texts

    def kept_audio(self):
        payload = json.loads(self.store.connection.execute(
            "SELECT payload_json FROM inbox_jobs WHERE job_id = ?", (self.job.job_id,)
        ).fetchone()[0])
        return Path(payload["kept_voice_path"])

    def test_a_transcriber_killed_mid_run_is_explained_kept_and_delivered_once_on_retry(self):
        (self.state / "hang").touch()

        def kill_when_started():
            started = self.state / "started"
            deadline = time.monotonic() + 20
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(0.2)
            os.kill(int(started.read_text()), signal.SIGKILL)  # what the OOM killer sends

        killer = threading.Thread(target=kill_when_started)
        killer.start()
        code, hc, send = self.run_real_transcriber(1)
        killer.join()

        self.assertEqual(code, bridge.SPEECH_WAITING_HANDLER_EXIT)
        send.assert_not_called()
        texts = self.receipt_texts()
        waiting = [text for text in texts if "I couldn't transcribe this voice note yet" in text]
        self.assertEqual(len(waiting), 1)
        self.assertIn("was stopped (signal 9), most likely for lack of memory", waiting[0])
        self.assertIn("retry automatically", waiting[0])
        self.assertEqual(self.kept_audio().read_bytes(), b"OggS-audio")
        hc.assert_called_once()  # the lead hears the note exists
        self.assertNotIn("Ship the hub fix.", hc.call_args.args[-1])

        # The inbox retries; the transcriber now finishes. One delivery, from the
        # kept audio, and the receipt reused rather than sent again.
        (self.state / "started").unlink()
        code, hc, _ = self.run_real_transcriber(2)
        self.assertEqual(code, 0)
        hc.assert_called_once()
        self.assertTrue(hc.call_args.args[-1].startswith("Ship the hub fix."))
        self.assertEqual(self.downloads, ["voice-file"])
        self.assertFalse(self.kept_audio().exists())
        receipts = self.store.connection.execute(
            "SELECT COUNT(*) FROM outbox_messages WHERE operation_id = ?",
            (f"herdr-turn:{self.job.job_id}:receipt",),
        ).fetchone()[0]
        self.assertEqual(receipts, 1)

        # A third run (a duplicate retry after a crash) delivers nothing more.
        code, hc, _ = self.run_real_transcriber(3)
        self.assertEqual(code, 0)
        hc.assert_not_called()

    def test_a_full_machine_defers_without_starting_the_transcriber(self):
        self.free_mb = 900
        code, hc, _ = self.run_real_transcriber(1)
        self.assertEqual(code, bridge.SPEECH_WAITING_HANDLER_EXIT)
        self.assertFalse((self.state / "started").exists())
        waiting = [text for text in self.receipt_texts() if "couldn't transcribe" in text]
        self.assertEqual(len(waiting), 1)
        self.assertIn("hq-bot is short of memory (0.9 GB free, transcription needs 2.0 GB)", waiting[0])
        hc.assert_called_once()

        # Memory frees up: the next retry transcribes and delivers once.
        self.free_mb = 4000
        code, hc, _ = self.run_real_transcriber(2)
        self.assertEqual(code, 0)
        self.assertTrue((self.state / "started").exists())
        hc.assert_called_once()
        self.assertTrue(hc.call_args.args[-1].startswith("Ship the hub fix."))


class TranscriptionSlotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.lock = Path(directory.name) / "transcription.lock"
        self.now = 0.0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def test_waits_for_memory_then_starts(self):
        readings = iter([800, 1200, 2000])
        with speech_runtime.transcription_slot(
            self.lock, required_mb=1600, available=lambda: next(readings),
            sleep=self.sleep, clock=self.clock, machine="hq-bot",
        ):
            pass
        self.assertEqual(self.now, 2 * speech_runtime.POLL_SECONDS)

    def test_gives_up_on_a_full_machine_with_a_plain_reason(self):
        with self.assertRaises(speech_runtime.TranscriptionDeferred) as caught:
            with speech_runtime.transcription_slot(
                self.lock, required_mb=1600, available=lambda: 1024,
                sleep=self.sleep, clock=self.clock, machine="hq-bot",
            ):
                self.fail("must not start short of memory")
        self.assertEqual(
            caught.exception.reason,
            "hq-bot is short of memory (1.0 GB free, transcription needs 1.6 GB)",
        )

    def test_one_transcription_at_a_time(self):
        with speech_runtime.transcription_slot(
            self.lock, available=lambda: 8000, sleep=self.sleep, clock=self.clock,
        ):
            with self.assertRaises(speech_runtime.TranscriptionDeferred) as caught:
                with speech_runtime.transcription_slot(
                    self.lock, available=lambda: 8000, sleep=self.sleep,
                    clock=self.clock, machine="hq-bot",
                ):
                    self.fail("a second transcription must wait for the first")
        self.assertIn("still transcribing another voice note", caught.exception.reason)
        self.assertGreaterEqual(self.now, speech_runtime.SLOT_WAIT_SECONDS)
        # Released: the next one starts at once.
        with speech_runtime.transcription_slot(
            self.lock, available=lambda: 8000, sleep=self.sleep, clock=self.clock,
        ):
            pass

    def test_the_slot_is_released_when_its_holder_is_killed(self):
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import fcntl,sys,time; h=open(sys.argv[1],'a'); "
             "fcntl.flock(h, fcntl.LOCK_EX); print('held', flush=True); time.sleep(60)",
             str(self.lock)],
            stdout=subprocess.PIPE, text=True,
        )
        self.assertEqual(holder.stdout.readline().strip(), "held")
        holder.kill()
        holder.wait()
        holder.stdout.close()
        with speech_runtime.transcription_slot(
            self.lock, available=lambda: 8000, sleep=self.sleep, clock=self.clock,
        ):
            pass
        self.assertEqual(self.now, 0.0)


class OrphanedInboxLeaseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = DurableStore(Path(directory.name) / "controller.sqlite3")
        self.addCleanup(self.store.close)
        self.store.ingest_update({"update_id": 9, "message": {
            "message_id": 1, "chat": {"id": 123, "type": "private"}, "from": {"id": 123},
            "voice": {"file_id": "f", "file_size": 10, "duration": 263},
        }}, now=100)

    def dead_pid(self):
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait()
        return process.pid

    def test_a_job_whose_worker_died_is_claimed_again_at_once(self):
        host = socket.gethostname()
        dead = f"{host}:{self.dead_pid()}:inbox:c77b9766"
        first = self.store.claim_job(dead, now=100, lease_seconds=1200)
        self.assertEqual(first.attempts, 1)
        # Well inside the twenty-minute lease, a new worker picks it up.
        again = self.store.claim_job(f"{host}:{os.getpid()}:inbox:abcd1234", now=110)
        self.assertIsNotNone(again)
        self.assertEqual((again.job_id, again.attempts), (first.job_id, 2))

    def test_a_worker_that_keeps_dying_is_backed_off_then_stopped(self):
        # At-once reclaim is for the first death. A job that kills its worker
        # every time must not crash-loop the daemon at full speed forever.
        host = socket.gethostname()
        dead = f"{host}:{self.dead_pid()}:inbox:c77b9766"
        now = 100.0
        self.store.claim_job(dead, now=now, lease_seconds=1200)
        self.assertIsNotNone(self.store.claim_job(dead, now=now + 1, lease_seconds=1200))
        waits = []
        while True:
            now += 1
            claimed = self.store.claim_job(dead, now=now, lease_seconds=1200)
            if claimed is not None:
                continue
            row = self.store.connection.execute(
                "SELECT state, attempts, available_at FROM inbox_jobs"
            ).fetchone()
            if row["state"] == "dead":
                break
            waits.append(row["available_at"] - now)
            now = row["available_at"]
        self.assertTrue(waits and all(wait > 0 for wait in waits))
        self.assertLessEqual(row["attempts"], 12)
        failure = self.store.claim_outbox("sender")
        self.assertIn("Processing stopped", failure.params["text"])

    def test_an_unexpected_handler_error_is_retried_not_a_daemon_crash(self):
        job = self.store.claim_job("worker", now=100)
        with patch.object(
            telegram_control.bridge, "process_update", side_effect=ValueError("boom")
        ), patch("sys.stdout", io.StringIO()):
            telegram_control.process_inbox_job(self.store, {}, job, "worker")
        row = self.store.connection.execute(
            "SELECT state, last_error FROM inbox_jobs"
        ).fetchone()
        self.assertEqual((row["state"], row["last_error"]), ("queued", "boom"))

    def test_a_live_worker_keeps_its_lease(self):
        host = socket.gethostname()
        self.store.claim_job(f"{host}:{os.getpid()}:inbox:live0001", now=100, lease_seconds=1200)
        self.assertIsNone(self.store.claim_job(f"{host}:{os.getpid()}:inbox:other001", now=110))


class ChunkBoundsTests(unittest.TestCase):
    def test_long_audio_is_cut_at_pauses_into_bounded_pieces(self):
        transcriber = load_transcriber()
        rate = 100  # samples per second keeps the arithmetic visible
        seconds = 263
        samples = [1000] * (seconds * rate)
        # A pause 1.3 s after each 30-second mark.
        for mark in range(30, seconds, 30):
            at = int((mark + 1.3) * rate)
            samples[at : at + 10] = [0] * 10
        bounds = transcriber.chunk_bounds(samples, rate)
        self.assertEqual(bounds[0][0], 0)
        self.assertEqual(bounds[-1][1], len(samples))
        for (_, end), (start, _) in zip(bounds, bounds[1:]):
            self.assertEqual(end, start)
            self.assertEqual(samples[start], 0, "cut inside the pause")
        for start, end in bounds:
            self.assertLessEqual(end - start, (transcriber.CHUNK_SECONDS + 2 * transcriber.SEARCH_SECONDS) * rate)

    def test_short_audio_is_one_piece(self):
        transcriber = load_transcriber()
        self.assertEqual(transcriber.chunk_bounds([1] * 3100, 100), [(0, 3100)])



class VoiceFailureEdgesTests(HerdrVoiceWaitsForSpeechTests):
    """Review findings on #68: every failure ends waiting or in one clear message."""

    test_missing_runtime_keeps_the_note_explains_once_and_tells_the_lead = None
    test_any_transcription_crash_waits_instead_of_stopping = None

    def topic_texts(self):
        texts = [item.params.get("text", "") for item in self.drain_outbox()]
        texts += [item.params.get("text", "") for item in self.drain_outbox()]
        return texts

    def test_a_full_disk_while_keeping_the_audio_waits_with_that_reason(self):
        with patch.object(
            on_message.shutil, "copyfile",
            side_effect=OSError(errno.ENOSPC, "No space left on device"),
        ):
            code, hc, _ = self.run_handler(1)
        self.assertEqual(code, bridge.SPEECH_WAITING_HANDLER_EXIT)
        waiting = [text for text in self.topic_texts() if "couldn't transcribe" in text]
        self.assertEqual(len(waiting), 1)
        self.assertIn("hq-bot is out of disk space", waiting[0])
        hc.assert_called_once()

    def fake_ffmpeg(self, stderr):
        ffmpeg = self.root / "ffmpeg"
        ffmpeg.write_text(f'#!/bin/sh\necho "{stderr}" >&2\nexit 1\n')
        ffmpeg.chmod(0o755)
        return patch.object(on_message, "FFMPEG_BINARY", ffmpeg)

    def assert_waits_out_of_disk_not_bad_audio(self):
        for attempt in (1, 2, 3):
            code, _, _ = self.run_handler(attempt, missing=[], convert=REAL_CONVERT_TO_WAV)
            self.assertEqual(code, bridge.SPEECH_WAITING_HANDLER_EXIT)
        texts = self.topic_texts()
        self.assertTrue(any("hq-bot is out of disk space" in text for text in texts))
        self.assertFalse(any(text.startswith("❌") for text in texts))

    def test_a_full_disk_while_writing_the_wav_waits_as_out_of_disk(self):
        with self.fake_ffmpeg("Error writing trailer: No space left on device"):
            self.assert_waits_out_of_disk_not_bad_audio()

    def test_a_free_space_shortfall_after_ffmpeg_fails_waits_as_out_of_disk(self):
        nearly_full = shutil.disk_usage(self.root)._replace(free=4 * 1024 * 1024)
        with self.fake_ffmpeg("av_interleaved_write_frame(): I/O error"), patch.object(
            on_message.shutil, "disk_usage", return_value=nearly_full
        ):
            self.assert_waits_out_of_disk_not_bad_audio()

    def test_a_full_disk_while_downloading_waits_then_delivers(self):
        def full(*args, **kwargs):
            # As telegram_bridge.download_telegram_file reports a failed save.
            try:
                raise OSError(errno.ENOSPC, "No space left on device")
            except OSError:
                raise bridge.BridgeError("Could not save the Telegram file temporarily.") from None

        with patch.object(self, "fake_download", side_effect=full):
            code, hc, _ = self.run_handler(1)
        self.assertEqual(code, bridge.SPEECH_WAITING_HANDLER_EXIT)
        self.assertTrue(any("hq-bot is out of disk space" in text for text in self.topic_texts()))
        code, hc, _ = self.run_handler(2, missing=[], transcript="Ship it.")
        self.assertEqual(code, 0)
        self.assertTrue(hc.call_args.args[-1].startswith("Ship it."))

    def test_an_older_worker_gets_one_clear_failure_not_a_promise(self):
        environment = self.env(1)
        del environment["TELEGRAM_CONTROL_SPEECH_WAIT"]
        with patch.object(self, "env", return_value=environment):
            code, hc, _ = self.run_handler(1)
        self.assertEqual(code, 0)
        texts = self.topic_texts()
        self.assertFalse(any("retry automatically" in text for text in texts))
        failed = [text for text in texts if text.startswith("❌")]
        self.assertEqual(len(failed), 1)
        self.assertIn("the speech model is missing on hq-bot", failed[0])
        self.assertIn("send it again", failed[0])
        hc.assert_not_called()
        self.assertEqual(list((self.root / "kept-voice").glob("*.ogg")), [], "a finished job keeps no audio")

    def test_input_that_fails_with_a_clean_runtime_is_downloaded_once_more_then_fails_clearly(self):
        bad = subprocess.CalledProcessError(1, ["ffmpeg"], stderr="Invalid data")
        code, _, _ = self.run_handler(1, missing=[], convert=bad)
        self.assertEqual(code, bridge.SPEECH_WAITING_HANDLER_EXIT)
        code, _, _ = self.run_handler(2, missing=[], convert=bad)
        self.assertEqual(code, 0)
        self.assertEqual(self.downloads, ["voice-file", "voice-file"])
        failed = [text for text in self.topic_texts() if text.startswith("❌")]
        self.assertEqual(len(failed), 1)
        self.assertIn("transcription failed on hq-bot, also from a fresh download", failed[0])
        self.assertIn("send it again", failed[0])
        self.assertEqual(list((self.root / "kept-voice").glob("*.ogg")), [], "a finished job keeps no audio")

    def test_after_waiting_a_busy_agent_shows_waiting_for_herdr(self):
        self.run_handler(1)
        self.topic_texts()
        busy = handoff.Terminal("t1", "t1:lead", self.root, "working")
        with patch.object(handoff, "deliver_prompt", side_effect=handoff.HerdrBusy("busy")), patch.object(
            self, "terminal", busy
        ):
            code, _, _ = self.run_handler(2, missing=[], transcript="Ship it.")
        self.assertEqual(code, bridge.HERDR_BUSY_HANDLER_EXIT)
        texts = self.topic_texts()
        self.assertTrue(texts, "the receipt must move on from the transcription wait")
        self.assertIn("Waiting for Herdr to accept your message", texts[-1])

    def test_after_a_week_of_waiting_the_lead_hears_it_gave_up(self):
        self.run_handler(1)
        self.topic_texts()
        with patch.object(telegram_control, "SPEECH_WAIT_MAX_ATTEMPTS", 1), patch.object(
            telegram_control.bridge, "process_update",
            side_effect=bridge.SpeechWaitingHandlerError("waiting"),
        ), patch.object(handoff, "inspect_terminal", return_value=self.terminal), patch.object(
            handoff, "hc", return_value={"started": True}
        ) as hc:
            telegram_control.process_inbox_job(self.store, {}, self.job, "worker")
        state = self.store.connection.execute(
            "SELECT state FROM inbox_jobs WHERE job_id = ?", (self.job.job_id,)
        ).fetchone()[0]
        self.assertEqual(state, "dead")
        hc.assert_called_once()
        self.assertIn("gave up", hc.call_args.args[-1])
        self.assertIn("telegram_control.py retry inbox", hc.call_args.args[-1])


class Killed(BaseException):
    """A handler stopped mid-turn: nothing after this line of it runs."""


class InterruptedHerdrDeliveryTests(HerdrVoiceWaitsForSpeechTests):
    """A handler killed around the Herdr delivery: the retry finishes the receipt."""

    test_missing_runtime_keeps_the_note_explains_once_and_tells_the_lead = None
    test_any_transcription_crash_waits_instead_of_stopping = None
    topic_texts = VoiceFailureEdgesTests.topic_texts

    def kill_once(self, owner, name, when=lambda *args, **kwargs: True):
        real = getattr(owner, name)
        fired = []

        def maybe_kill(*args, **kwargs):
            if not fired and when(*args, **kwargs):
                fired.append(True)
                raise Killed()
            return real(*args, **kwargs)

        return patch.object(owner, name, side_effect=maybe_kill, autospec=True)

    def deliveries(self, hc):
        return [call for call in hc.call_args_list if call.args and call.args[0] == "send"]

    def test_killed_before_delivery_delivers_on_the_retry(self):
        with self.kill_once(handoff, "write_state"), self.assertRaises(Killed):
            self.run_handler(1, missing=[], transcript="Ship the hub fix.")
        self.assertIn("Sending to Herdr", self.topic_texts()[-1])
        code, hc, _ = self.run_handler(2, missing=[], transcript="Ship the hub fix.")
        self.assertEqual(code, 0)
        sends = self.deliveries(hc)
        self.assertEqual(len(sends), 1)
        self.assertTrue(sends[0].args[-1].startswith("Ship the hub fix.\n\n"))
        texts = self.topic_texts()
        self.assertIn("Delivered", texts[-1])
        self.assertIn("Ship the hub fix.", texts[-1])

    def test_killed_during_delivery_fails_the_receipt_clearly(self):
        with self.kill_once(handoff, "deliver_to_terminal"), self.assertRaises(Killed):
            self.run_handler(1, missing=[], transcript="Ship the hub fix.")
        code, hc, _ = self.run_handler(2, missing=[], transcript="Ship the hub fix.")
        self.assertEqual(code, 0)
        self.assertEqual(self.deliveries(hc), [], "an unconfirmed delivery is never typed twice")
        texts = self.topic_texts()
        self.assertIn("unconfirmed", texts[-1])
        self.assertIn("Check the pane", texts[-1])

    def test_killed_after_delivery_finishes_the_receipt(self):
        with self.kill_once(
            DurableStore, "stage_herdr_receipt_edit",
            when=lambda store, job_id, stage, params: stage == handoff.HerdrReceiptStage.WORKING,
        ), self.assertRaises(Killed):
            self.run_handler(1, missing=[], transcript="Ship the hub fix.")
        code, hc, _ = self.run_handler(2, missing=[], transcript="Ship the hub fix.")
        self.assertEqual(code, 0)
        self.assertEqual(self.deliveries(hc), [])
        texts = self.topic_texts()
        self.assertIn("Delivered", texts[-1])
        self.assertIn("Ship the hub fix.", texts[-1])


class ControlVoiceFailureEditsItsReceiptTests(unittest.TestCase):
    """On the Control path a failed note finishes 'Control is transcribing…'."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = DurableStore(Path(directory.name) / "controller.sqlite3")
        self.addCleanup(self.store.close)
        self.update = {"update_id": 6, "message": {
            "message_id": 44, "chat": {"id": 123, "type": "private"}, "from": {"id": 123},
            "voice": {"file_id": "f", "file_size": 10, "duration": 3},
        }}
        self.environment = {
            "TELEGRAM_CONTROL_DB": str(self.store.path),
            "TELEGRAM_CONTROL_JOB_ID": "77",
            "TELEGRAM_CHAT_ID": "123",
            "TELEGRAM_CHAT_TYPE": "private",
            "TELEGRAM_MESSAGE_THREAD_ID": "",
            "TELEGRAM_FROM_ID": "123",
            "TELEGRAM_FROM_USERNAME": "owner",
            "TELEGRAM_CONTROL_SETTINGS_JSON": json.dumps({"control_agent": {"enabled": True}}),
        }
        self.failed = on_message.VoiceFailed(
            "transcription failed on hq-bot, also from a fresh download", "To retry, send it again."
        )

    def run_handler(self, transcribe):
        with patch.dict(os.environ, self.environment, clear=True), patch(
            "sys.stdin", io.StringIO(json.dumps(self.update))
        ), patch.object(on_message, "forum_is_authorized_or_prompt", return_value=True), patch.object(
            on_message, "transcribe_voice_note", side_effect=transcribe
        ), patch.object(on_message, "send_message") as send:
            self.assertEqual(on_message.main(), 0)
        send.assert_not_called()

    def sent(self):
        items = []
        while (item := self.store.claim_outbox("sender")) is not None:
            items.append(item)
            self.store.complete_outbox(item.message_id, "sender", {"message_id": 900 + item.message_id})
        return items

    def test_a_receipt_not_yet_sent_carries_the_failure(self):
        self.run_handler(self.failed)
        items = self.sent()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].method, "sendMessage")
        self.assertEqual(items[0].params["text"], self.failed.owner_text())

    def test_a_sent_receipt_is_edited_to_the_failure(self):
        receipts = []

        def fail_after_the_receipt_is_sent(voice):
            receipts.extend(self.sent())
            raise self.failed

        self.run_handler(fail_after_the_receipt_is_sent)
        self.assertEqual([item.method for item in receipts], ["sendMessage"])
        self.assertIn("transcribing", receipts[0].params["text"])
        edits = self.sent()
        self.assertEqual([item.method for item in edits], ["editMessageText"])
        self.assertEqual(edits[0].params["message_id"], 900 + receipts[0].message_id)
        self.assertEqual(edits[0].params["text"], self.failed.owner_text())


class WorkerAdvertisesSpeechWaitTests(unittest.TestCase):
    def test_the_worker_tells_the_handler_it_retries_waiting_voice(self):
        update = {"update_id": 1, "message": {
            "message_id": 1, "chat": {"id": 123, "type": "private"}, "from": {"id": 123},
            "voice": {"file_id": "f", "file_size": 10, "duration": 3},
        }}
        with patch.object(bridge, "update_authorization_failure", return_value=None), patch.object(
            bridge.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)
        ) as run:
            bridge.process_update({"chat_id": 123, "handler_path": str(ROOT / "on_message.py")}, update)
        self.assertEqual(run.call_args.kwargs["env"]["TELEGRAM_CONTROL_SPEECH_WAIT"], "1")


class SpokenRepliesAreOptionalTests(unittest.TestCase):
    def test_a_missing_piper_alone_leaves_status_healthy_like_doctor(self):
        import argparse
        import io
        from test_voice_never_drops import make_runtime

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        speech = root / "speech"
        ffmpeg = make_runtime(speech)
        (speech / "venv/bin/piper").unlink()
        output = io.StringIO()
        with patch.object(telegram_control.helper_paths, "IS_LINUX", True), patch.object(
            speech_runtime, "linux_speech_dir", return_value=speech
        ), patch.object(speech_runtime, "default_ffmpeg", return_value=ffmpeg), patch(
            "sys.stdout", output
        ):
            telegram_control.status_command(argparse.Namespace(db=root / "c.sqlite3"))
        status = json.loads(output.getvalue())
        self.assertTrue(status["healthy"], status["problems"])
        self.assertEqual(status["speech_runtime"]["spoken_replies"], "cannot speak")


if __name__ == "__main__":
    unittest.main()
