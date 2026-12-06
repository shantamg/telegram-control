"""Herdr launches honor the workspace's ai-accounts binding."""

import importlib.machinery
import importlib.util
import json
import os
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import ai_accounts
import herdr_accounts


ROOT = Path(__file__).resolve().parents[1]
CREDENTIALS = {"ANTHROPIC_API_KEY": "inherited", "OPENAI_API_KEY": "inherited", "KEEP": "yes"}


class UnattendedClaudeTest(unittest.TestCase):
    TEMPLATE = ["/usr/bin/python3", "/x/claude-trust-launcher.py", "/usr/bin/env", "TZ=UTC",
                "/home/u/.local/bin/claude", "--permission-mode", "auto", "task"]

    def test_setting_follows_the_claude_executable(self):
        argv = herdr_accounts.unattended_claude(self.TEMPLATE)
        self.assertEqual(argv, [*self.TEMPLATE[:5], "--settings", herdr_accounts.CLAUDE_SETTINGS,
                                *self.TEMPLATE[5:]])
        self.assertEqual(json.loads(herdr_accounts.CLAUDE_SETTINGS),
                         {"skillOverrides": {"auto-mode-setup": "off"}})
        self.assertEqual(herdr_accounts.unattended_claude(argv), argv)

    def test_launch_without_a_claude_executable_is_unchanged(self):
        self.assertEqual(herdr_accounts.unattended_claude(["codex", "claude-task"]), ["codex", "claude-task"])


class BoundLaunchTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        config_patch = mock.patch.object(ai_accounts, "config_dir", return_value=self.root / "config")
        config_patch.start()
        self.addCleanup(config_patch.stop)
        self.bound = self.root / "bound"
        self.unbound = self.root / "unbound"
        for path in (self.bound / "src", self.unbound):
            path.mkdir(parents=True)
        self.profile = self.save_profile("Hfs", self.root / "hfs-claude", self.root / "hfs-codex")
        ai_accounts._save_binding(self.bound, self.profile, replace=False)

    def save_profile(self, label, claude, codex):
        for home in (claude, codex):
            if home is not None:
                home.mkdir(mode=0o700)
        path = ai_accounts._profile_path(label)
        path.parent.mkdir(parents=True, exist_ok=True)
        ai_accounts._write_private(path, json.dumps({
            "label": label, "claude": claude and str(claude), "codex": codex and str(codex),
        }), replace=True)
        return ai_accounts.Profile(label, claude, codex)

    def launch(self, provider, argv, directory, environ=CREDENTIALS):
        with mock.patch.object(Path, "cwd", return_value=directory):
            return herdr_accounts.bound_launch(provider, argv, environ)

    def test_named_launch_passes_account_home_to_core_without_touching_binding(self):
        home = self.profile.codex
        home.chmod(0o700)
        reply = {"address": "t20", "first_message": {"sent": True}}
        with mock.patch("herdr_history.rpc", return_value=[{"result": reply}]) as core:
            self.assertEqual(herdr_accounts.launch_named(
                "hfs", "codex", "task", "worker", str(self.bound), "t3", True), reply)
        (method, params), = core.call_args.args[0]
        self.assertEqual(method, "terminal.run")
        self.assertEqual(params["env"], {"HERDR_AGENT_HOME": str(home), "CODEX_HOME": str(home)})
        self.assertEqual(params["argv"], ["codex", "task"])
        self.assertEqual(params["parent"], "t3")
        self.assertEqual(params["labels"]["agent.config_dir"], str(home))
        self.assertEqual(ai_accounts.project_profile(self.bound), self.profile)

    def test_named_launch_refuses_invalid_home_before_core(self):
        self.profile.codex.chmod(0o755)
        with mock.patch("herdr_history.rpc") as core:
            with self.assertRaisesRegex(ValueError, "0700"):
                herdr_accounts.launch_named("hfs", "codex", "task", "worker", str(self.bound), None, False)
        core.assert_not_called()

    def test_status_does_not_accept_an_api_key_or_return_status_details(self):
        self.profile.codex.chmod(0o700)
        with mock.patch("shutil.which", return_value="/test/bin/codex"), \
                mock.patch.dict(os.environ, {"OPENAI_API_KEY": "invented", "HC_TERMINAL_ID": "t1"}), \
                mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(
                    [], 0, b"", b"Logged in using an API key: invented")) as run:
            status = herdr_accounts.named_status("hfs", "codex")
        self.assertEqual(status, {"home": str(self.profile.codex), "signed_in": False})
        self.assertNotIn("OPENAI_API_KEY", run.call_args.kwargs["env"])
        self.assertNotIn("HC_TERMINAL_ID", run.call_args.kwargs["env"])

    def test_bound_claude_uses_profile_home_and_clears_inherited_credentials(self):
        argv, env = self.launch("claude", ["/usr/bin/python3", "trust.py", "claude"], self.bound / "src")
        self.assertEqual(argv, ["/usr/bin/python3", "trust.py", "claude"])
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(self.root / "hfs-claude"))
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertEqual(env["OPENAI_API_KEY"], "inherited")
        self.assertEqual(env["KEEP"], "yes")

    def test_bound_codex_matches_ai_accounts_run_and_keeps_role_flag_first(self):
        option = ["-c", 'cli_auth_credentials_store="file"']
        argv, env = self.launch("codex", ["codex-herdr", "resume", "x"], self.bound)
        self.assertEqual(argv, ["codex-herdr", *option, "resume", "x"])
        self.assertEqual(env["CODEX_HOME"], str(self.root / "hfs-codex"))
        self.assertNotIn("OPENAI_API_KEY", env)
        argv, _ = self.launch("codex", ["codex-herdr", "--herdr-review", "task"], self.bound)
        self.assertEqual(argv, ["codex-herdr", "--herdr-review", *option, "task"])

    def test_codex_directory_flag_selects_the_binding(self):
        argv, env = self.launch("codex", ["codex-herdr", "-C", str(self.bound)], self.unbound)
        self.assertEqual(env["CODEX_HOME"], str(self.root / "hfs-codex"))

    def test_unbound_directory_keeps_todays_launch(self):
        for provider in ("claude", "codex"):
            argv, env = self.launch(provider, ["cli", "task"], self.unbound,
                                    {**CREDENTIALS, "CODEX_HOME": "/x", "CLAUDE_CONFIG_DIR": "/y"})
            self.assertEqual(argv, ["cli", "task"])
            self.assertEqual(env, {**CREDENTIALS, "CODEX_HOME": "/x", "CLAUDE_CONFIG_DIR": "/y"})

    def test_null_profile_home_means_cli_default(self):
        self.save_profile("Hfs", None, None)
        argv, env = self.launch("codex", ["codex-herdr"], self.bound, {**CREDENTIALS, "CODEX_HOME": "/x"})
        self.assertEqual(argv, ["codex-herdr"])
        self.assertNotIn("CODEX_HOME", env)
        self.assertNotIn("OPENAI_API_KEY", env)

    def test_pinned_home_overrides_binding_and_is_not_inherited(self):
        pinned = {**CREDENTIALS, herdr_accounts.PINNED_HOME: ""}
        argv, env = self.launch("codex", ["codex-herdr", "resume", "x"], self.bound, pinned)
        self.assertEqual(argv, ["codex-herdr", "resume", "x"])
        self.assertNotIn("CODEX_HOME", env)
        self.assertNotIn(herdr_accounts.PINNED_HOME, env)
        other = self.root / "other-codex"
        argv, env = self.launch("codex", ["codex-herdr"], self.unbound,
                                {**CREDENTIALS, herdr_accounts.PINNED_HOME: str(other)})
        self.assertEqual(env["CODEX_HOME"], str(other))
        self.assertIn("-c", argv)

    def test_broken_binding_refuses_the_launch(self):
        ai_accounts._profile_path("Hfs").unlink()
        with self.assertRaisesRegex(ai_accounts.AccountError, "missing"):
            self.launch("claude", ["claude"], self.bound)


def load_script(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class ClaudeTemplateTest(unittest.TestCase):
    def test_install_wraps_claude_template_once_and_keeps_a_backup(self):
        host = load_script("herdr_host_accounts", ROOT / "deploy/herdr-host.py")
        with tempfile.TemporaryDirectory() as directory:
            template = Path(directory) / "claude.md"
            original = ('---\ncommand: /usr/bin/python3 "/h/trust.py" "/h/claude" --permission-mode auto\n'
                        "description: Claude Code\n---\nBody\n")
            template.write_text(original)
            launcher = Path("/h/.local/bin/herdr-account")
            host.wrap_claude_template(template, launcher)
            wrapped = template.read_text()
            self.assertEqual(wrapped, original.replace(
                "command: /usr/bin/python3", "command: /h/.local/bin/herdr-account claude /usr/bin/python3"))
            host.wrap_claude_template(template, launcher)
            self.assertEqual(template.read_text(), wrapped)
            self.assertEqual(template.with_name("claude.md.before-herdr-account").read_text(), original)
            host.wrap_claude_template(Path(directory) / "missing.md", launcher)


class ResumeTest(unittest.TestCase):
    def setUp(self):
        self.resume = load_script("herdr_resume", ROOT / "skills/herdr-session/scripts/herdr-resume")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cwd = directory.name
        self.calls = []

    def fake_core(self, terminals, parent_reply):
        def core(method, **params):
            self.calls.append((method, params))
            if method == "terminal.get":
                return terminals[params["terminal"]]
            if method == "terminal.list":
                return {"terminals": []}
            if method == "terminal.run":
                return {"address": "t9"}
            raise AssertionError(method)
        self.resume.core = core
        self.resume.rpc = lambda calls: [parent_reply]
        self.resume.show = lambda address, layout, source: {"terminal": address}
        # CI runners have no codex CLI; the command line itself isn't under test here.
        self.resume.agent_command = lambda kind, identity, template: [kind, "resume", identity]

    def closed(self, parent, labels=()):
        return {"t1k": {
            "address": "t1k", "state": "finished", "cwd": self.cwd, "name": "n", "parent": parent,
            "die_with_parent": False, "notify": True,
            "labels": {"agent.kind": "codex", "agent.session": "01a22fe2-8094-7dd0-9154-8e42e3c40709",
                       **dict(labels)},
        }}

    def run_params(self):
        return next(params for method, params in self.calls if method == "terminal.run")

    def test_codex_resume_pins_recorded_home(self):
        self.fake_core(self.closed(None), {})
        self.resume.resume("t1k")
        self.assertEqual(self.run_params()["env"], {herdr_accounts.PINNED_HOME: ""})
        self.calls.clear()
        self.fake_core(self.closed(None, {"agent.config_dir": self.cwd}), {})
        self.resume.resume("t1k")
        self.assertEqual(self.run_params()["env"],
                         {"CODEX_HOME": self.cwd, herdr_accounts.PINNED_HOME: self.cwd})

    def test_live_parent_on_another_machine_keeps_link_without_attaching(self):
        live = {"result": {"state": "live", "created_ms": 5}}
        self.fake_core(self.closed("mac/t33"), live)
        self.assertEqual(self.resume.resume("t1k"), {"terminal": "t9"})
        params = self.run_params()
        self.assertIsNone(params["parent"])
        self.assertTrue(params["no_parent"])
        self.assertEqual(params["labels"]["agent.parent"], "mac/t33")

    def test_caller_can_attach_a_foreign_parent_it_owns(self):
        live = {"result": {"state": "live", "created_ms": 5}}
        self.fake_core(self.closed("mac/t33"), live)
        deferred = self.resume.resume("t1k", defer_foreign_parent=True)["deferred"]
        self.assertFalse(any(method == "terminal.run" for method, _ in self.calls))
        self.assertEqual((deferred["parent"], deferred["parent_created_ms"]), ("mac/t33", 5))
        self.assertTrue(self.resume.owns_parent({"state": "live", "created_ms": 5}, deferred))
        self.assertFalse(self.resume.owns_parent({"state": "live", "created_ms": 6}, deferred))
        self.assertFalse(self.resume.owns_parent({"state": "finished", "created_ms": 5}, deferred))

    def test_resume_on_attaches_from_the_parents_machine_or_falls_back(self):
        deferred = {"deferred": {"params": {"argv": ["codex"]}, "parent": "mac/t33", "parent_created_ms": 5,
                                 "layout": {}, "source": "t1k"}}
        for local, expected in (({"state": "live", "created_ms": 5, "address": "t33"}, "attach"),
                                ({"state": "live", "created_ms": 6, "address": "t33"}, "fallback")):
            remote_calls, runs = [], []

            def run(command, **kwargs):
                args = command[command.index("--") + 4:]
                remote_calls.append(args)
                if "--defer-foreign-parent" in args:
                    out = deferred
                elif args[0] == "herdr-show":
                    out = {"terminal": "mmc-bot/" + args[1]}
                else:
                    out = {"terminal": "mmc-bot/t8"}
                return mock.Mock(returncode=0, stdout=json.dumps(out), stderr="")

            self.resume.rpc = lambda calls, local=local: [{"result": local}]
            self.resume.core = lambda method, **params: runs.append(params) or {"address": "mmc-bot/t9"}
            with mock.patch.object(self.resume.subprocess, "run", run):
                answer = self.resume.resume_on("mmc-bot", "t1k")
            if expected == "attach":
                self.assertEqual(answer, {"terminal": "mmc-bot/t9"})
                self.assertEqual(runs, [{"argv": ["codex"], "on": "mmc-bot", "parent": "t33"}])
                self.assertEqual(remote_calls[-1][:2], ["herdr-show", "t9"])
            else:
                self.assertEqual(answer, {"terminal": "mmc-bot/t8"})
                self.assertEqual(runs, [])
                self.assertEqual(remote_calls[-1], ["herdr-resume", "t1k"])


if __name__ == "__main__":
    unittest.main()
