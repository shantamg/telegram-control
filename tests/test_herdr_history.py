import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import herdr_accounts
import herdr_history as history


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/herdr-session/scripts"
CODEX_ID = "019ac347-ffff-7123-8000-001122334455"
CLAUDE_ID = "edfb90aa-1234-4234-8000-001122334455"
CLAIMED_OLD_ID = "019ac345-ffff-7123-8000-001122334455"
HC = shutil.which(history.hc_command())


class HistoryRecorderTest(unittest.TestCase):
    def test_captures_only_exact_identity_and_follows_new_session_in_same_pane(self):
        row = {"address": "t3", "state": "live", "pid": 123,
               "status": {"app": "codex"}, "labels": {"agent.session": CLAIMED_OLD_ID}}
        layout = {"spaces": [{"id": "sp1", "name": "One / Two", "tabs": [
            {"id": "tb2", "name": "Notes / Draft", "root": {"content": {"terminal": "t3"}}},
        ]}]}
        rows = [row, {**row, "address": "peer/t3"}, {**row, "address": "t2", "state": "finished"}]
        with patch.object(history, "rpc", side_effect=[
            [{"result": {"value": layout}}],
            [{"result": {}}],
        ]) as rpc, patch.object(history, "snapshot", return_value=rows), patch.object(history, "provider_home", return_value=None), patch(
            "herdr_telegram.agent_process", return_value=456
        ), patch(
            "herdr_telegram.provider_session_id", return_value=CODEX_ID
        ) as provider:
            history.record_sessions()
        provider.assert_called_with(456, "codex", row["labels"], config_dir=None)
        self.assertEqual(rpc.call_args.args[0], [("terminal.label", {"terminal": "t3", "labels": {
            "agent.space_id": "sp1", "agent.space_name": "One / Two", "agent.tab_id": "tb2",
            "agent.tab_name": "Notes / Draft", "agent.kind": "codex", "agent.session": CODEX_ID,
        }})])
        with patch("herdr_telegram.agent_process", return_value=456), patch(
            "herdr_telegram.provider_session_id", return_value=None
        ):
            self.assertIsNone(history.live_session_id(row))


    def test_records_provider_homes_with_exact_session(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for kind, identity in (("claude", CLAUDE_ID), ("codex", CODEX_ID)):
                default = root / f".{kind}"
                account = root / f"account-{kind}"
                saved_default = "" if kind == "claude" else str(default)
                for environ, expected, personal in (
                    (b"HOME=/unused\0", saved_default, identity),
                    (f"{history.PROVIDER_HOME[kind]}={default}\0".encode(), str(default), identity),
                    (f"{history.PROVIDER_HOME[kind]}={account}\0".encode(), str(account), ""),
                ):
                    with self.subTest(kind=kind, environ=environ):
                        row = {"address": "t3", "state": "live", "pid": 123,
                               "status": {"app": kind}, "labels": {
                                   "agent.config_dir": str(default), "agent.personal_home": CLAIMED_OLD_ID}}
                        if kind == "claude":
                            row["labels"]["agent.config_dir_explicit"] = CLAIMED_OLD_ID
                        with patch.object(history, "rpc", side_effect=[
                            [{"result": {"value": {}}}],
                            [{"result": {}}],
                        ]) as rpc, patch.object(history, "snapshot", return_value=[row]), patch.object(Path, "home", return_value=root), patch.object(
                            history.sys, "platform", "linux"
                        ), patch.object(Path, "read_bytes", return_value=environ), patch(
                            "herdr_telegram.agent_process", return_value=456
                        ), patch("herdr_telegram.provider_session_id", return_value=identity):
                            history.record_sessions()
                        labels = {**row["labels"], **rpc.call_args.args[0][0][1]["labels"]}
                        self.assertEqual(labels["agent.config_dir"], expected)
                        self.assertEqual(labels["agent.personal_home"], personal)
                        self.assertEqual(labels.get("agent.config_dir_explicit", ""),
                                         identity if kind == "claude" and expected else "")


    def test_unreadable_claude_environment_keeps_known_explicit_home(self):
        with tempfile.TemporaryDirectory() as directory:
            row = {"address": "t3", "state": "live", "pid": 123,
                   "status": {"app": "claude"}, "labels": {
                       "agent.kind": "claude", "agent.session": CLAUDE_ID,
                       "agent.config_dir": str(Path(directory) / ".claude"),
                       "agent.config_dir_explicit": CLAUDE_ID, "agent.personal_home": CLAUDE_ID}}
            with patch.object(history, "rpc", side_effect=[
                [{"result": {"value": {}}}],
            ]) as rpc, patch.object(history, "snapshot", return_value=[row]), patch.object(Path, "home", return_value=Path(directory)), patch.object(
                history.sys, "platform", "linux"
            ), patch.object(Path, "read_bytes", side_effect=PermissionError), patch(
                "herdr_telegram.agent_process", return_value=456
            ), patch("herdr_telegram.provider_session_id", return_value=CLAUDE_ID):
                history.record_sessions()
            self.assertEqual(rpc.call_count, 1)


class PassTest(unittest.TestCase):
    """What a pass records when its shortcuts (snapshot, one shared ps) fail."""

    LAYOUT = {"spaces": [{"id": "sp1", "name": "One", "tabs": [
        {"id": "tb1", "name": "Notes", "root": {"content": {"terminal": "t3"}}}]}]}

    def fake_core(self, script):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        core = Path(scratch.name) / "hc"
        core.write_text("#!/bin/sh\n" + script)
        core.chmod(0o755)
        self.patch(history, "hc_command", return_value=str(core))

    def patch(self, target, name, **kwargs):
        patcher = patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def row(self, address="t3", **fields):
        return {"address": address, "state": "live", "pid": 100, "status": {"app": "codex"}, "labels": {}, **fields}

    def core_state(self, rows, listed=None):
        """Serve these rows by snapshot (`rows` may be an error) and by terminal.list; returns the label writes."""
        self.patch(history, "snapshot", side_effect=rows if isinstance(rows, Exception) else lambda *a: rows)
        written = {}

        def rpc(calls, timeout=20):
            replies = []
            for method, params in calls:
                if method == "terminal.list":
                    replies.append({"result": {"terminals": listed}})
                elif method == "doc.get":
                    replies.append({"result": {"value": self.LAYOUT}})
                else:
                    written.setdefault(params["terminal"], {}).update(params["labels"])
                    replies.append({"result": {}})
            return replies

        self.patch(history, "rpc", side_effect=rpc)
        self.patch(history, "provider_home", return_value=None)
        return written

    def test_snapshot_is_the_first_line_and_does_not_wait_for_the_stream_to_end(self):
        rows = [{"address": "t3"}, {"address": "peer/t3"}]
        line = json.dumps({"params": {"terminals": rows}})
        self.fake_core(f"echo '{line}'\necho '{{}}'\nexec sleep 60\n")
        self.assertEqual(history.snapshot(timeout=30), rows)

    def test_a_snapshot_that_stalls_part_way_ends_at_the_timeout(self):
        self.fake_core("printf '{\"params\":'\nexec sleep 8\n")
        started = time.monotonic()
        with self.assertRaises(history.HistoryError):
            history.snapshot()
        self.assertLess(time.monotonic() - started, 7)

    def test_a_stream_without_a_snapshot_is_an_error(self):
        for script in ("exit 1\n", "echo '{\"params\": {\"seq\": 1}}'\n", "echo '{\"params\": null}'\n"):
            with self.subTest(script=script):
                self.fake_core(script)
                with self.assertRaises(history.HistoryError):
                    history.snapshot(timeout=30)

    def test_sessions_are_recorded_from_terminal_list_when_the_stream_fails(self):
        written = self.core_state(history.HistoryError("no stream"), listed=[self.row()])
        with patch("herdr_telegram.process_table", return_value={}), patch(
            "herdr_telegram.agent_process", return_value=101
        ), patch("herdr_telegram.provider_session_id", return_value=CODEX_ID):
            history.record_sessions()
        self.assertEqual(written["t3"]["agent.session"], CODEX_ID)

    def test_a_failed_snapshot_is_not_tried_again_on_the_next_pass(self):
        self.core_state(history.HistoryError("no stream"), listed=[])
        terminals = history.Terminals()
        self.assertEqual((terminals.read(), terminals.read()), ([], []))
        self.assertEqual(history.snapshot.call_count, 1)

    def test_a_failed_ps_still_records_a_layout_change(self):
        row = self.row(status={"app": "zsh"}, labels={"agent.session": CODEX_ID, "agent.tab_name": "Old"})
        written = self.core_state([row])
        with patch("herdr_telegram.subprocess.check_output",
                   side_effect=subprocess.CalledProcessError(1, "ps")):
            history.record_sessions()
        self.assertEqual(written["t3"]["agent.tab_name"], "Notes")

    def test_a_pid_reused_after_the_shared_ps_is_not_recorded(self):
        written = self.core_state([self.row(pid=200)])
        before = "200 1 sh\n201 200 codex\n"
        after = "200 1 sh\n999 1 sh\n201 999 codex\n"
        with patch("herdr_telegram.subprocess.check_output", side_effect=[before, after, after]), patch(
            "herdr_telegram.provider_session_id", return_value=CODEX_ID
        ):
            history.record_sessions()
        self.assertEqual(written, {})

    def test_a_session_that_lives_three_seconds_is_recorded(self):
        """The loop looks every 2 s: a session live from t=1 to t=4 is seen, whatever wakes the loop."""
        clock = [0.0]
        seen = []

        def record(*_):
            if 1 <= clock[0] < 4:
                seen.append(clock[0])
            clock[0] += 0.1
            if clock[0] > 40:
                raise KeyboardInterrupt

        def sleep(seconds):
            clock[0] += seconds

        def ready(streams, _w, _x, timeout=None):  # the start event is on the stream at t=1
            clock[0] = max(clock[0], 1.0)
            return streams, [], []

        self.fake_core("echo '{\"params\": {\"type\": \"status\", \"terminal\": \"t3\"}}'\nexec sleep 8\n")
        with patch.object(history, "record_sessions", side_effect=record), patch.object(
            history.time, "sleep", side_effect=sleep
        ), patch.object(history.time, "monotonic", side_effect=lambda: clock[0]), patch.object(
            history.select, "select", side_effect=ready
        ), self.assertRaises(KeyboardInterrupt):
            history.watch()
        self.assertTrue(seen, "never looked while the session was live")


@unittest.skipUnless(HC, "Herdr Core is required for the isolated integration test")
class IsolatedHistoryTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="hc-history-", dir="/tmp")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.cwd = self.root / "workspace"
        self.cwd.mkdir()
        binary = self.root / ".local/bin"
        binary.mkdir(parents=True)
        (binary / "hc").symlink_to(Path(HC).resolve())
        # Stands in for the installed account launcher: drop the provider word, run the rest.
        (binary / "herdr-account").write_text('#!/bin/sh\nshift\nexec "$@"\n')
        (binary / "herdr-account").chmod(0o755)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("HC_")}
        self.env.update({
            "HOME": str(self.root), "HC_SOCKET": str(self.root / "core.sock"), "HC_SESSION": "history-test",
            "XDG_CONFIG_HOME": str(self.root / "config"), "XDG_DATA_HOME": str(self.root / "data"),
            "XDG_STATE_HOME": str(self.root / "state"), "XDG_RUNTIME_DIR": str(self.root),
            "PATH": str(binary) + os.pathsep + self.env.get("PATH", os.defpath),
        })
        self.addCleanup(self.run_command, HC, "server", "stop", check=False)
        self.run_command(HC, "server", "start")
        self.assertTrue((self.root / "core.sock").is_socket())

    def run_command(self, *command, check=True):
        return subprocess.run(command, cwd=self.cwd, env=self.env, check=check, capture_output=True,
                              text=True, timeout=20)

    def core(self, method, **params):
        with patch.dict(os.environ, self.env, clear=True):
            return history.result(history.rpc([(method, params)])[0])

    def test_closed_conversations_resume_with_saved_ids_and_layout(self):
        parent = self.core("terminal.run", argv=["/bin/sleep", "120"], cwd=str(self.cwd))["address"]
        for kind, session, flag in (("codex", CODEX_ID, "resume"), ("claude", CLAUDE_ID, "--resume")):
            with self.subTest(kind=kind):
                wrapper = self.root / ".local/bin" / kind
                marker = self.cwd / f"{kind}.conversation"
                marker.write_text(session)
                config = self.root / "custom claude" if kind == "claude" else None
                if config:
                    config.mkdir()
                env_check = f'  [ "$CLAUDE_CONFIG_DIR" = "{config}" ] || exit 24\n' if config else ""
                # A resumed Claude also gets the setting that keeps its setup dialog off.
                settings = (
                    'if [ "$#" -gt 0 ]; then\n'
                    '  [ "$1" = --settings ] && [ "$2" = \'%s\' ] || exit 26\n  shift 2\nfi\n'
                    % herdr_accounts.CLAUDE_SETTINGS if kind == "claude" else ""
                )
                wrapper.write_text(
                    '#!/bin/sh\n' + settings + 'if [ "$#" = 2 ]; then\n'
                    f'  [ "$1" = "{flag}" ] && [ "$2" = "$(cat {marker.name})" ] || exit 23\n'
                    + env_check +
                    '  [ -n "$HC_TERMINAL_ID" ] || exit 25\n'
                    f'  pwd > {kind}.resumed\nfi\nexec /bin/sleep 120\n'
                )
                wrapper.chmod(0o755)
                original = self.core("terminal.run", argv=[str(wrapper)], cwd=str(self.cwd),
                                     name=f"work-{kind}", parent=parent, outlive_parent=True)["address"]
                self.run_command(SCRIPTS / "herdr-show", original, "--space", "Project / Name",
                                 "--tab", f"{kind} / Notes")
                with patch.dict(os.environ, self.env, clear=True), patch.object(
                    history, "live_session_id", side_effect=lambda row, processes=None: (kind, session, config)
                    if row["address"] == original else None,
                ):
                    history.record_sessions()
                stored = self.core("terminal.get", terminal=original)["labels"]
                self.assertEqual(stored["agent.session"], session)
                self.assertEqual(stored["agent.kind"], kind)
                self.run_command(HC, "kill", original)
                if kind == "claude":
                    self.run_command(HC, "kill", parent)
                doc = self.core("doc.get", name=history.DOC)
                if kind == "codex":
                    # App tab close removes the pane before the user browses history.
                    doc["value"]["spaces"][0]["tabs"] = []
                    self.core("doc.set", name=history.DOC, value=doc["value"], version=doc["version"])
                else:
                    # Killing directly can leave the closed pane in an existing split tab.
                    space, tab = history.find_placement(doc["value"]["spaces"], original)
                    tab["root"]["children"].append({"id": "sibling", "type": "block", "content": {}})
                    self.core("doc.set", name=history.DOC, value=doc["value"], version=doc["version"])

                closed = self.run_command(SCRIPTS / "herdr-tree", "--all").stdout
                self.assertIn(f"{original}  Project / Name / {kind} / Notes", closed)
                self.assertIn("[closed ", closed)
                restored = json.loads(self.run_command(SCRIPTS / "herdr-resume", original).stdout)["terminal"]
                replay = json.loads(self.run_command(SCRIPTS / "herdr-resume", original).stdout)["terminal"]
                self.assertEqual(restored, replay)
                active = self.core("terminal.get", terminal=restored)
                settings = ["--settings", herdr_accounts.CLAUDE_SETTINGS] if kind == "claude" else []
                launcher = [str(self.root / ".local/bin/herdr-account"), kind] if kind == "claude" else []
                self.assertEqual(active["argv"], [*launcher, str(wrapper), *settings, flag, session])
                self.assertEqual(active["name"], f"work-{kind}")
                self.assertEqual(active["parent"], parent if kind == "codex" else None)
                self.assertEqual(active["labels"]["agent.parent"], parent)
                resumed_marker = self.cwd / f"{kind}.resumed"
                deadline = time.monotonic() + 5
                while not resumed_marker.is_file() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(resumed_marker.is_file(), f"{kind} did not reopen the conversation")
                self.assertEqual(resumed_marker.read_text().strip(), str(self.cwd))
                spaces = self.core("doc.get", name=history.DOC)["value"]["spaces"]
                space, tab = history.find_placement(spaces, restored)
                self.assertEqual(space["id"], stored["agent.space_id"])
                self.assertEqual(tab["id"], stored["agent.tab_id"])
                self.assertEqual(tab["name"], f"{kind} / Notes")
                self.assertEqual(history.find_placement(spaces, original), (None, None))
                if kind == "claude":
                    self.assertEqual(tab["root"]["children"][1]["id"], "sibling")
                self.assertEqual(self.core("terminal.get", terminal=original)["state"], "finished")
                self.run_command(HC, "kill", restored)

        missing = self.run_command(SCRIPTS / "herdr-resume", parent, check=False)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("no verified conversation ID", missing.stderr)
