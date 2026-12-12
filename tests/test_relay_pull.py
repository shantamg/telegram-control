"""Pull relay: a peer spools its requests and the hub watches for them."""

from tests import live_manager_guard  # noqa: F401
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import helper_paths
import herdr_telegram as handoff
import owner_alert
import relay_poll
from durable_store import DurableStore, StoreError


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "herdr_telegram.py"

# What an older peer does with `watch`: read to EOF, then fail on the missing address.
OLD_PEER = r"""
import json, sys
raw = sys.stdin.read()
request = json.loads(raw)
try:
    request["address"]
except KeyError as exc:
    print(json.dumps({"error": str(exc)}))
    raise SystemExit(1)
"""


class PullRelayCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        # Where a peer process run with HOME and XDG_CONFIG_HOME under self.root
        # looks for its spool: helper_paths follows XDG only on Linux.
        if helper_paths.IS_LINUX:
            self.config = self.root / "config" / "telegram-bridge"
        else:
            self.config = self.root / "Library" / "Application Support" / "telegram-bridge"
        self.config.mkdir(parents=True)
        for target, value in (
            (handoff.helper_paths, self.config), (handoff.bridge, self.config),
        ):
            patcher = patch.object(target, "CONFIG_DIR", value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(handoff, "RELAY_CONFIG", self.config / "herdr-relay.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def relay_config(self, value: dict) -> None:
        (self.config / "herdr-relay.json").write_text(json.dumps(value))

    def peer_process(self, *, old: bool = False) -> subprocess.Popen:
        """A real peer relay process on this spool, as the forced SSH command runs it."""
        environment = {
            **os.environ,
            "HOME": str(self.root),
            "SSH_ORIGINAL_COMMAND": "telegram-control",
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_DATA_HOME": str(self.root / "data"),
            "PYTHONPATH": str(ROOT),
        }
        command = [sys.executable, "-c", OLD_PEER] if old else [sys.executable, str(SCRIPT), "relay"]
        return subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=environment, cwd=self.root,
        )


class PeerSpoolTests(PullRelayCase):
    def test_no_hub_returns_queued_within_the_wait_and_keeps_the_request(self):
        self.relay_config({"hub_mode": "pull"})
        started = time.monotonic()
        with patch.object(handoff, "PULL_WAIT", 0.5):
            result = handoff.hub_call({"action": "text", "key": "k", "text": "hi"})
        self.assertTrue(result["queued"])
        self.assertLess(time.monotonic() - started, handoff.PULL_WAIT + 2)
        pending = handoff.pending_requests()
        self.assertEqual([entry["id"] for entry in pending], [result["request_id"]])
        self.assertEqual(pending[0]["request"]["text"], "hi")

    def test_cli_prints_queued_and_exits_zero(self):
        self.relay_config({"hub_mode": "pull"})
        terminal = handoff.Terminal("t1", "t1:agent", self.root, "idle")
        stdout = io.StringIO()
        with patch.object(sys, "argv", ["herdr-telegram", "text", "--key", "k"]), patch(
            "sys.stdin", io.StringIO("hello")
        ), patch("sys.stdout", stdout), patch.object(
            handoff, "current_terminal_address", return_value="t1"
        ), patch.object(handoff, "inspect_terminal", return_value=terminal), patch.object(
            handoff, "PULL_WAIT", 0.3
        ), patch.object(handoff, "relay_call") as push:
            self.assertEqual(handoff.main(), 0)
        result = json.loads(stdout.getvalue())
        self.assertTrue(result["queued"])
        self.assertIn("queued", result["note"])
        push.assert_not_called()
        [entry] = handoff.pending_requests()
        self.assertEqual(entry["request"]["address"], "t1")
        self.assertEqual(entry["request"]["target_id"], "t1:agent")

    def test_answer_reaches_the_waiting_caller(self):
        self.relay_config({"hub_mode": "pull"})

        def hub():
            for _ in range(50):
                pending = handoff.pending_requests()
                if pending:
                    handoff.store_answer(pending[0]["id"], {"text": "queued", "url": "u"})
                    return
                time.sleep(0.05)

        thread = threading.Thread(target=hub)
        thread.start()
        result = handoff.pull_call({"action": "text"}, wait=5)
        thread.join()
        self.assertEqual(result, {"text": "queued", "url": "u"})
        self.assertEqual(list((self.config / "relay-spool").glob("*.json")), [])
        self.assertEqual(list((self.config / "relay-spool").glob("*.answer")), [])

    def test_an_error_answer_raises_like_a_push_error(self):
        def hub():
            for _ in range(50):
                pending = handoff.pending_requests()
                if pending:
                    handoff.store_answer(pending[0]["id"], {"error": "Unsupported Herdr action."})
                    return
                time.sleep(0.05)

        thread = threading.Thread(target=hub)
        thread.start()
        with self.assertRaisesRegex(StoreError, "Unsupported Herdr action"):
            handoff.pull_call({"action": "nope"}, wait=5)
        thread.join()

    def test_a_duplicate_answer_is_ignored(self):
        request_id = handoff.spool_request({"action": "text"})
        self.assertEqual(handoff.store_answer(request_id, {"text": "first"}), "stored")
        self.assertEqual(handoff.store_answer(request_id, {"text": "second"}), "ignored")
        self.assertEqual(handoff.take_answer(request_id), {"text": "first"})
        # Once collected, the id is unknown: a late repeat is still ignored.
        self.assertEqual(handoff.store_answer(request_id, {"text": "third"}), "ignored")
        self.assertEqual(handoff.store_answer("f" * 32, {"text": "x"}), "ignored")
        with self.assertRaises(StoreError):
            handoff.store_answer("../etc/passwd", {"text": "x"})

    def test_old_requests_and_uncollected_answers_are_swept(self):
        old = handoff.spool_request({"action": "text"})
        answered = handoff.spool_request({"action": "text"})
        handoff.store_answer(answered, {"text": "queued"})
        later = time.time() + handoff.SPOOL_REQUEST_MAX_AGE + 10
        handoff.sweep_spool(now=later)
        self.assertEqual(list((self.config / "relay-spool").iterdir()), [])
        self.assertNotIn(old, [entry["id"] for entry in handoff.pending_requests()])

    def test_push_mode_is_unchanged_without_hub_mode(self):
        self.relay_config({"hub": "tc-hub"})
        with patch.object(handoff, "relay_call", return_value={"text": "queued"}) as push:
            self.assertEqual(handoff.hub_call({"action": "text"}, timeout=220), {"text": "queued"})
        push.assert_called_once_with("tc-hub", {"action": "text"}, timeout=220)
        self.assertFalse((self.config / "relay-spool").exists())

    def test_prune_is_refused_on_a_pull_peer(self):
        self.relay_config({"hub_mode": "pull"})
        args = type("Args", (), {"address": None, "dry_run": True, "outbound_idle_days": 7})()
        with self.assertRaisesRegex(StoreError, "Run prune on the Telegram receiver"):
            handoff.run_prune(args)


class PeerRelayActionTests(PullRelayCase):
    def serve(self, request: dict):
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "telegram-control"}), patch(
            "sys.stdin", io.StringIO(json.dumps(request))
        ):
            return handoff.serve_relay(None)

    def test_peer_refuses_actions_it_does_not_serve(self):
        for action in ("link", "text", "reply", "owner-alert", "prune", None):
            with self.subTest(action=action), patch.object(handoff, "inspect_terminal") as inspect:
                with self.assertRaisesRegex(StoreError, "supports only"):
                    self.serve({"action": action, "address": "t1"})
                inspect.assert_not_called()

    def test_one_shot_answer_action(self):
        request_id = handoff.spool_request({"action": "text"})
        self.assertEqual(self.serve({"action": "answer", "id": request_id, "result": {"a": 1}}),
                         {"answer": "stored"})
        self.assertEqual(self.serve({"action": "answer", "id": request_id, "result": {"a": 2}}),
                         {"answer": "ignored"})

    def test_watch_accepts_only_answers(self):
        request_id = handoff.spool_request({"action": "text", "text": "hi"})
        process = self.peer_process()
        channel = handoff.LineChannel(process.stdout.fileno(), process.stdin.fileno())
        try:
            channel.send({"action": "watch"})
            self.assertEqual(channel.receive(20)["watch"], "ready")
            streamed = channel.receive(10)
            self.assertEqual(streamed["id"], request_id)
            channel.send({"action": "deliver", "address": "t1", "prompt": "rm -rf"})
            self.assertIn("only answers", channel.receive(10)["error"])
            channel.send({"action": "answer", "id": request_id, "result": {"text": "queued"}})
            for _ in range(50):
                if (self.config / "relay-spool" / f"{request_id}.answer").exists():
                    break
                time.sleep(0.1)
            self.assertEqual(handoff.take_answer(request_id), {"text": "queued"})
        finally:
            relay_poll.finish(process)


class HubPollTests(PullRelayCase):
    def setUp(self):
        super().setUp()
        DurableStore(self.config / "controller.sqlite3").close()

    def test_pull_peers_lists_only_two_way_peers_marked_pull(self):
        self.relay_config({"peers": {
            "mmc-bot": {"ssh": "tc-mmc", "pull": True},
            "slam-bot": {"ssh": "tc-slam"},
            "mac": {"outbound_only": True, "pull": True, "ssh": "tc-mac"},
            "bad": {"ssh": "Bad Alias", "pull": True},
        }})
        self.assertEqual(relay_poll.pull_peers(), {"mmc-bot": "tc-mmc"})

    def test_a_repeated_request_runs_once(self):
        calls = []

        def serve(peer, request):
            calls.append((peer, request))
            return {"text": "queued"}

        first = relay_poll.answer_request("mmc-bot", "a" * 32, {"action": "text"}, serve=serve)
        again = relay_poll.answer_request("mmc-bot", "a" * 32, {"action": "text"}, serve=serve)
        self.assertEqual(first, again)
        self.assertEqual(len(calls), 1)
        # Another peer's request with the same id is its own.
        relay_poll.answer_request("lovely-bot", "a" * 32, {"action": "text"}, serve=serve)
        self.assertEqual(len(calls), 2)

    def test_errors_become_error_answers(self):
        def serve(peer, request):
            raise StoreError("The linked Herdr agent changed or closed.")

        result = relay_poll.answer_request("mmc-bot", "b" * 32, {"action": "text"}, serve=serve)
        self.assertEqual(result, {"error": "The linked Herdr agent changed or closed."})

        def broken(peer, request):
            return request["address"]

        self.assertIn("invalid", relay_poll.answer_request("mmc-bot", "c" * 32, {}, serve=broken)["error"])

    def test_old_answers_are_forgotten(self):
        relay_poll.answer_request("mmc-bot", "d" * 32, {}, serve=lambda peer, request: {"ok": True})
        self.assertEqual(relay_poll.forget_old_answers(now=time.time() + 8 * 86400), 1)

    def test_peer_actions_without_a_terminal_use_the_handler_hook(self):
        with patch.dict(handoff.PEER_REQUEST_HANDLERS, {"owner-alert": lambda peer, request: {"alert": peer}}):
            result = relay_poll.answer_request("mmc-bot", "e" * 32, {"action": "owner-alert"})
        self.assertEqual(result, {"alert": "mmc-bot"})

    def test_requests_are_answered_in_order_over_a_real_peer_process(self):
        ids = [handoff.spool_request({"action": "text", "text": str(n)}) for n in range(5)]
        seen = []

        def serve(peer, request):
            seen.append(request["text"])
            return {"text": "queued", "n": request["text"]}

        stop = threading.Event()
        answer = lambda peer, request_id, request: relay_poll.answer_request(peer, request_id, request, serve=serve)
        thread = threading.Thread(target=relay_poll.watch_peer, args=("mmc-bot", "tc-mmc"), kwargs={
            "stop": stop, "connect": lambda alias: self.peer_process(), "answer": answer,
        })
        thread.start()
        try:
            self.wait_for(lambda: len(list((self.config / "relay-spool").glob("*.answer"))) == 5)
        finally:
            stop.set()
            thread.join(30)
        self.assertEqual(seen, ["0", "1", "2", "3", "4"])
        self.assertEqual([handoff.take_answer(i)["n"] for i in ids], ["0", "1", "2", "3", "4"])

    def test_a_dropped_session_resumes_without_loss_or_duplicates(self):
        first = handoff.spool_request({"action": "text", "text": "first"})
        second = handoff.spool_request({"action": "text", "text": "second"})
        runs = []
        sessions = []

        def serve(peer, request):
            runs.append(request["text"])
            if request["text"] == "second" and len(sessions) == 1:
                # The hub ran it but the session dies before the answer is sent.
                sessions[0].kill()
            return {"text": "queued", "n": request["text"]}

        def connect(alias):
            process = self.peer_process()
            sessions.append(process)
            return process

        stop = threading.Event()
        answer = lambda peer, request_id, request: relay_poll.answer_request(peer, request_id, request, serve=serve)
        thread = threading.Thread(target=relay_poll.watch_peer, args=("mmc-bot", "tc-mmc"), kwargs={
            "stop": stop, "connect": connect, "answer": answer, "backoff": (0.1,),
        })
        thread.start()
        try:
            self.wait_for(lambda: (self.config / "relay-spool" / f"{second}.answer").exists())
        finally:
            stop.set()
            thread.join(30)
        self.assertGreaterEqual(len(sessions), 2)
        self.assertEqual(runs, ["first", "second"])  # streamed again, run once
        self.assertEqual(handoff.take_answer(first)["n"], "first")
        self.assertEqual(handoff.take_answer(second)["n"], "second")

    def test_a_crashed_caller_request_is_answered_once_by_the_next_watch(self):
        # The CLI spooled and died; nobody waits. The next watch still runs it once.
        request_id = handoff.spool_request({"action": "text", "text": "orphan"})
        runs = []
        answer = lambda peer, rid, request: relay_poll.answer_request(
            peer, rid, request, serve=lambda p, r: runs.append(r["text"]) or {"text": "queued"})
        for _ in range(2):
            process = self.peer_process()
            try:
                stop = threading.Event()
                timer = threading.Timer(3, stop.set)
                timer.start()
                relay_poll.watch_session("mmc-bot", process, stop=stop, answer=answer)
                timer.cancel()
            finally:
                relay_poll.finish(process)
        self.assertEqual(runs, ["orphan"])
        self.assertEqual(handoff.take_answer(request_id), {"text": "queued"})

    def test_an_older_peer_without_watch_is_recognised(self):
        process = self.peer_process(old=True)
        try:
            with self.assertRaisesRegex(relay_poll.OldPeer, "address"):
                relay_poll.watch_session("mmc-bot", process, stop=threading.Event(), ready_timeout=2)
        finally:
            relay_poll.finish(process)

    def test_watch_peer_backs_off_from_an_older_peer(self):
        stop = threading.Event()
        # The old peer never says ready: wait 2 s for it, as the test above does, not the 20 s default.
        session = relay_poll.watch_session
        quick = lambda *args, **kwargs: session(*args, ready_timeout=2, **kwargs)
        with patch.object(relay_poll, "log") as log, patch.object(relay_poll, "watch_session", quick):
            relay_poll.watch_peer(
                "mmc-bot", "tc-mmc", stop=stop, connect=lambda alias: self.peer_process(old=True),
                old_peer_backoff=0.01, sessions=1,
            )
        self.assertIn("no watch yet", log.call_args[0][1])

    def test_a_pull_peers_alert_owner_is_spooled_and_delivered(self):
        # One process plays both sides: the peer spools (hub_mode pull) and the
        # hub serves mmc-bot's alert through watch into its own outbox.
        self.relay_config({"hub_mode": "pull", "peers": {"mmc-bot": {"ssh": "tc-mmc", "pull": True}}})
        outcome = {}

        def job():
            outcome["text"] = owner_alert.alert(
                "site", "down", "reservations site is down", send=handoff.send_owner_alert,
                directory=self.root / "alerts",
            )

        stop = threading.Event()
        poller = threading.Thread(target=relay_poll.watch_peer, args=("mmc-bot", "tc-mmc"), kwargs={
            "stop": stop, "connect": lambda alias: self.peer_process(),
        })
        with patch.object(handoff.bridge, "load_config", return_value={"chat_id": 4242, "owner_user_id": 4242}):
            caller = threading.Thread(target=job)
            caller.start()
            poller.start()
            try:
                caller.join(40)
            finally:
                stop.set()
                poller.join(30)
        self.assertEqual(outcome["text"], "site down: down queued")
        with DurableStore(self.config / "controller.sqlite3") as store:
            rows = store.connection.execute(
                "SELECT operation_id, params_json FROM outbox_messages WHERE operation_id GLOB 'owner-alert:*'"
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["operation_id"].startswith("owner-alert:mmc-bot:site:"))
        params = json.loads(rows[0]["params_json"])
        self.assertEqual(params["chat_id"], 4242)
        self.assertIn("reservations site is down", params["text"])
        self.assertEqual(handoff.pending_requests(), [])

    def test_a_pull_peers_alert_with_no_hub_is_queued_not_failed(self):
        self.relay_config({"hub_mode": "pull"})
        with patch.object(handoff, "PULL_WAIT", 0.3):
            text = owner_alert.alert("site", "down", "x", send=handoff.send_owner_alert, directory=self.root / "alerts")
        self.assertEqual(text, "site down: down queued for the hub")
        [entry] = handoff.pending_requests()
        self.assertEqual(entry["request"]["action"], "owner-alert")

    def wait_for(self, condition, seconds: float = 30) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.1)
        self.fail("timed out")


if __name__ == "__main__":
    unittest.main()
