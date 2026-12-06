"""A voice note survives its transcriber being killed and a machine out of memory.

The incident, 2026-12-05: a 4:23 voice note's transcriber grew to 3.4 GB on an
8 GB host, the kernel's out-of-memory killer took it, systemd stopped the whole
service with it, and the receipt said "Transcribing…" for forty minutes while
the job waited out its lease. These tests drive the real transcriber
subprocess path with a stand-in transcriber that can be killed, and a memory
probe that reports a full machine.
"""

import importlib.util
import json
import os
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

import on_message
import speech_runtime
import telegram_bridge as bridge
from durable_store import DurableStore
from test_voice_never_drops import HerdrVoiceWaitsForSpeechTests

ROOT = Path(__file__).resolve().parents[1]
REAL_TRANSCRIBE_WAV = on_message.transcribe_wav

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

        with patch.object(on_message.helper_paths, "SPEECH_RUNTIME_DIR", self.speech), patch.object(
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


if __name__ == "__main__":
    unittest.main()
