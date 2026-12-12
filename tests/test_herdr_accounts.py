"""Herdr launches honor the workspace's ai-accounts binding."""

from tests import live_manager_guard  # noqa: F401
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
NAMED_STATUS = herdr_accounts.named_status  # setUp stands in for it; one test checks the real one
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


    def test_desk_read_is_the_only_permission_added(self):
        with tempfile.TemporaryDirectory() as temp:
            desk = Path(temp).resolve() / "new desk"
            desk.mkdir()
            (desk / "DESK.md").write_text("# New desk")
            base = herdr_accounts.unattended_claude(self.TEMPLATE)
            argv = herdr_accounts.unattended_claude(base, str(desk))
            self.assertEqual(herdr_accounts.unattended_claude(argv, str(desk)), argv)
        self.assertEqual(argv.count("--settings"), 1)
        self.assertEqual(json.loads(argv[argv.index("--settings") + 1]), {
            "skillOverrides": {"auto-mode-setup": "off"},
            "permissions": {"allow": [f"Read(/{desk}/**)"]},
        })

    def test_glob_in_desk_name_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            desk = Path(temp).resolve() / "desk*"
            desk.mkdir()
            (desk / "DESK.md").write_text("# New desk")
            with self.assertRaises(ValueError):
                herdr_accounts.unattended_claude(self.TEMPLATE, str(desk))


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
        self.lovely = self.save_profile("Lovely", self.root / "lovely-claude", self.root / "lovely-codex")
        self.xdg = self.root / "xdg"
        templates = self.xdg / "herdr-core/templates"
        templates.mkdir(parents=True)
        for provider, launcher in (("claude", "herdr-account"), ("codex", "codex")):
            (templates / f"{provider}.md").write_text(
                f"---\ncommand: {Path.home() / '.local/bin' / launcher} --x\ndescription: d\n---\n")
        self.desks = self.root / "desks"
        for desk in ("tooling", "other"):
            (self.desks / desk / "work").mkdir(parents=True)
            (self.desks / desk / "DESK.md").write_text("# desk\n")
        self.signed_in = {"hfs": True, "lovely": True}
        for patch in (
            mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.xdg), "DESK_ROOT": str(self.desks)}),
            mock.patch.object(herdr_accounts, "named_status", side_effect=lambda name, provider: {
                "home": str(getattr(ai_accounts.load_profile(name), provider)),
                "signed_in": self.signed_in[name]}),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def policy(self, cutover=True, **desks):
        desks = desks or {"tooling": {"accounts": ["hfs", "lovely"], "mode": "balance", "cutover": cutover}}
        (self.xdg / "desk").mkdir(exist_ok=True)
        (self.xdg / "desk/accounts.json").write_text(json.dumps({"desks": desks}))

    def save_profile(self, label, claude, codex):
        for home in (claude, codex):
            if home is not None:
                home.mkdir(exist_ok=True)
                home.chmod(0o700)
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

    def test_explicit_options_cross_core_without_replacing_the_profile_or_task(self):
        for provider, model, effort, flags in (
            ("claude", "fable", "high", ["--model", "fable", "--effort", "high"]),
            ("codex", "gpt-6.2-astra", "xhigh", ["-m", "gpt-6.2-astra", "-c", 'model_reasoning_effort="xhigh"']),
        ):
            with self.subTest(provider=provider):
                home = str(self.profile.home(provider))
                reply = {"address": "t20", "first_message": {"sent": True}}
                with mock.patch("herdr_history.rpc", return_value=[{"result": reply}]) as core:
                    herdr_accounts.launch_named("hfs", provider, "task", "worker", str(self.bound),
                                                None, False, model=model, effort=effort)
                (method, params), = core.call_args.args[0]
                self.assertEqual(method, "terminal.run")
                self.assertEqual(params["argv"], [provider, "task"])
                self.assertEqual(params["labels"]["agent.model"], model)
                self.assertEqual(params["labels"]["agent.effort"], effort)
                argv, env = self.launch(provider, [provider, "task"], self.bound, params["env"])
                self.assertEqual(argv[-len(flags)-1:], [*flags, "task"])
                self.assertEqual(env[ai_accounts.HOME_VARIABLE[provider]], home)
                self.assertNotIn("HERDR_AGENT_MODEL", env)
                self.assertNotIn("HERDR_AGENT_EFFORT", env)

    def test_provider_argv_reaches_fake_executables_on_path_without_fallback(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for provider, model, effort in (("claude", "fable", "high"), ("codex", "gpt-6.2-astra", "xhigh")):
            binary = bin_dir / provider
            binary.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n"
                              "case \"$*\" in *unavailable*) echo 'model unavailable on this account' >&2; exit 19;; esac\n")
            binary.chmod(0o755)
            for requested in (model, "unavailable"):
                argv, env = self.launch(provider, [provider, "task"], self.bound, {
                    "PATH": str(bin_dir) + os.pathsep + os.defpath,
                    "HERDR_AGENT_MODEL": requested, "HERDR_AGENT_EFFORT": effort,
                })
                result = subprocess.run(argv, env=env, capture_output=True, text=True)
                args = result.stdout.splitlines()
                if provider == "codex":
                    self.assertEqual(args[-5:], ["-m", requested, "-c", f'model_reasoning_effort="{effort}"', "task"])
                else:
                    self.assertEqual(args[-5:], ["--model", requested, "--effort", effort, "task"])
                self.assertEqual(result.returncode, 19 if requested == "unavailable" else 0)
                if result.returncode:
                    self.assertIn("model unavailable on this account", result.stderr)

    def test_explicit_options_cannot_bypass_cutover(self):
        self.policy()
        cwd = str(self.desks / "tooling/work")
        with mock.patch("herdr_history.rpc") as core:
            for provider in ("codex", "claude"):
                with self.assertRaisesRegex(ValueError, "only on hfs or lovely"):
                    herdr_accounts.launch_named(None, provider, "task", "worker", cwd, None, False,
                                                model="some-model")
                with self.assertRaisesRegex(ValueError, "effort"):
                    herdr_accounts.launch_named("hfs", provider, "task", "worker", cwd, None, False,
                                                effort="typo")
            core.assert_not_called()

    def test_named_launch_refuses_a_bare_cli_template_before_core(self):
        (self.xdg / "herdr-core/templates/codex.md").write_text("---\ncommand: codex\n---\n")
        with mock.patch("herdr_history.rpc") as core:
            with self.assertRaisesRegex(ValueError, "template does not start through"):
                herdr_accounts.launch_named("hfs", "codex", "task", "worker", str(self.bound), None, False)
        core.assert_not_called()

    def test_named_launch_under_cutover_needs_a_signed_in_allowed_account(self):
        self.policy()
        work = str(self.desks / "tooling/work")
        self.signed_in["hfs"] = False
        with mock.patch("herdr_history.rpc", return_value=[{"result": {"address": "t2"}}]) as core:
            with self.assertRaisesRegex(herdr_accounts.AccountRefused, "only on hfs or lovely"):
                herdr_accounts.launch_named("hfs", "claude", "task", "worker", work, None, False)
            core.assert_not_called()
            self.assertEqual(herdr_accounts.launch_named(
                "lovely", "claude", "task", "worker", work, None, False), {"address": "t2"})

    # The launcher (herdr-account and the Codex wrapper, so every Herdr template) at exec.
    def test_cut_over_desk_refuses_personal_unknown_and_signed_out_at_exec(self):
        self.policy()
        work = self.desks / "tooling/work"
        pin = herdr_accounts.PINNED_HOME
        for provider in ("claude", "codex"):
            for environ in (CREDENTIALS, {**CREDENTIALS, pin: ""},
                            {**CREDENTIALS, pin: str(self.root / "unknown")}):
                with self.subTest(provider=provider, pin=environ.get(pin)):
                    with self.assertRaisesRegex(herdr_accounts.AccountRefused, "Personal, unknown or signed out"):
                        self.launch(provider, [provider, "task"], work, environ)
        self.signed_in["hfs"] = False
        with self.assertRaises(herdr_accounts.AccountRefused):
            self.launch("claude", ["claude"], work, {**CREDENTIALS, pin: str(self.profile.claude)})
        self.signed_in["hfs"] = True
        argv, env = self.launch("claude", ["claude"], work, {**CREDENTIALS, "ANTHROPIC_AUTH_TOKEN": "x",
                                                              "OPENAI_IDENTITY_TOKEN_FILE": "/t",
                                                              pin: str(self.profile.claude)})
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(self.profile.claude))
        self.assertFalse(set(herdr_accounts.PROVIDER_OVERRIDES) & set(env))
        self.assertEqual(env["KEEP"], "yes")
        ai_accounts._save_binding(work, self.lovely, replace=False)
        _, env = self.launch("codex", ["codex"], work)
        self.assertEqual(env["CODEX_HOME"], str(self.lovely.codex))

    def test_template_launch_at_a_cut_over_desk_needs_a_routed_template(self):
        self.policy()
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                pinned = {herdr_accounts.PINNED_HOME: str(self.profile.home(provider))}
                herdr_accounts.check_launch(provider, self.desks / "tooling/work", pinned)
                template = self.xdg / "herdr-core/templates" / f"{provider}.md"
                template.write_text(f"---\ncommand: {provider}\n---\n")
                with self.assertRaisesRegex(ValueError, "template does not start through"):
                    herdr_accounts.check_launch(provider, self.desks / "tooling/work", pinned)
                herdr_accounts.check_launch(provider, self.desks / "other/work", {})

    def test_other_desks_and_cutover_off_keep_todays_launch(self):
        for case, folder in (("other desk", self.desks / "other/work"), ("off", self.desks / "tooling/work")):
            with self.subTest(case):
                self.policy(cutover=case != "off")
                self.assertEqual(self.launch("claude", ["claude", "t"], folder), (["claude", "t"], CREDENTIALS))

    def test_a_worktree_outside_the_desk_maps_to_it_through_the_repo_link(self):
        self.policy()
        checkout = self.root / "checkout"
        (checkout / ".git/worktrees/wt").mkdir(parents=True)
        (checkout / ".git/worktrees/wt/commondir").write_text("../..\n")
        worktree = self.root / "wt"
        (worktree / "src").mkdir(parents=True)
        (worktree / ".git").write_text(f"gitdir: {checkout}/.git/worktrees/wt\n")
        (self.desks / "tooling/repo").symlink_to(checkout)
        self.assertEqual(herdr_accounts.desk_of(worktree / "src"), self.desks / "tooling")
        with self.assertRaises(herdr_accounts.AccountRefused):
            self.launch("claude", ["claude"], worktree / "src")

    def test_an_unreadable_policy_refuses_launches_at_a_desk(self):
        (self.xdg / "desk").mkdir()
        (self.xdg / "desk/accounts.json").write_text("{not json")
        with self.assertRaisesRegex(herdr_accounts.AccountRefused, "cannot read"):
            self.launch("claude", ["claude"], self.desks / "other/work")
        self.assertEqual(self.launch("claude", ["claude"], self.unbound), (["claude"], CREDENTIALS))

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
            status = NAMED_STATUS("hfs", "codex")
        self.assertEqual(status, {"home": str(self.profile.codex), "signed_in": False})
        self.assertNotIn("OPENAI_API_KEY", run.call_args.kwargs["env"])
        self.assertNotIn("HC_TERMINAL_ID", run.call_args.kwargs["env"])

    def test_bound_claude_uses_profile_home_and_clears_inherited_credentials(self):
        argv, env = self.launch("claude", ["/usr/bin/python3", "trust.py", "claude"], self.bound / "src")
        self.assertEqual(argv, ["/usr/bin/python3", "trust.py", "claude"])
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(self.root / "hfs-claude"))
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("OPENAI_API_KEY", env)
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
        with self.assertRaisesRegex(ValueError, "missing"):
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
        root = Path(self.cwd)
        patch = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root / "xdg"), "DESK_ROOT": str(root / "desks")})
        patch.start()
        self.addCleanup(patch.stop)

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

    def test_claude_resume_does_not_pin_cli_default_home(self):
        root = Path(self.cwd)
        default = root / ".claude"
        default.mkdir()
        account = root / "account-claude"
        account.mkdir()
        with mock.patch.object(Path, "home", return_value=root):
            for saved, expected in (
                ("", {herdr_accounts.PINNED_HOME: ""}),
                (str(default), {herdr_accounts.PINNED_HOME: ""}),
                (str(account), {"CLAUDE_CONFIG_DIR": str(account), herdr_accounts.PINNED_HOME: str(account)}),
            ):
                with self.subTest(saved=saved):
                    self.calls.clear()
                    self.fake_core(self.closed(None, {"agent.kind": "claude", "agent.config_dir": saved}), {})
                    self.resume.resume("t1k")
                    self.assertEqual(self.run_params()["env"], expected)
                    _, env = herdr_accounts.bound_launch("claude", ["claude", "--resume", "x"],
                                                         {**os.environ, **expected})
                    if saved == str(account):
                        self.assertEqual(env["CLAUDE_CONFIG_DIR"], saved)
                    else:
                        self.assertNotIn("CLAUDE_CONFIG_DIR", env)

    def test_explicit_claude_default_home_round_trips(self):
        import herdr_history as history

        root = Path(self.cwd).resolve()
        default = root / ".claude"
        default.mkdir()
        closed = self.closed(None, {"agent.kind": "claude"})
        row = {**closed["t1k"], "state": "live", "pid": 123, "status": {"app": "claude"}}
        identity = row["labels"]["agent.session"]
        with mock.patch.object(Path, "home", return_value=root):
            with mock.patch.object(history, "rpc", side_effect=[
                [{"result": {"terminals": [row]}}, {"result": {"value": {}}}],
                [{"result": {}}],
            ]) as rpc, mock.patch.object(history.sys, "platform", "linux"), mock.patch.object(
                Path, "read_bytes", return_value=f"CLAUDE_CONFIG_DIR={default}\0".encode()
            ), mock.patch("herdr_telegram.agent_process", return_value=456), mock.patch(
                "herdr_telegram.provider_session_id", return_value=identity
            ):
                history.record_sessions()
            recorded = {**row["labels"], **rpc.call_args.args[0][0][1]["labels"]}
            self.assertEqual(recorded["agent.config_dir"], str(default))
            closed["t1k"]["labels"] = recorded
            self.fake_core(closed, {})
            self.resume.resume("t1k")
            params = self.run_params()
            self.assertEqual(params["env"], {
                "CLAUDE_CONFIG_DIR": str(default), herdr_accounts.PINNED_HOME: str(default)})
            self.assertEqual(params["labels"]["agent.config_dir"], str(default))
            self.assertEqual(params["labels"]["agent.config_dir_explicit"], identity)
            _, env = herdr_accounts.bound_launch("claude", params["argv"], params["env"])
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(default))

    def test_legacy_codex_default_home_still_pins_file_credentials(self):
        root = Path(self.cwd)
        default = root / ".codex"
        default.mkdir()
        with mock.patch.object(Path, "home", return_value=root):
            self.fake_core(self.closed(None, {"agent.config_dir": str(default)}), {})
            self.resume.resume("t1k")
            params = self.run_params()
            self.assertEqual(params["env"], {"CODEX_HOME": str(default), herdr_accounts.PINNED_HOME: str(default)})
            argv, env = herdr_accounts.bound_launch("codex", params["argv"], {**os.environ, **params["env"]})
            self.assertEqual(argv, ["codex", "-c", 'cli_auth_credentials_store="file"', *params["argv"][1:]])
            self.assertEqual(env["CODEX_HOME"], str(default))

    def test_resume_starts_through_the_account_launcher(self):
        local = Path(self.cwd) / "home/.local/bin"
        local.mkdir(parents=True)
        identity = "01a22fe2-8094-7dd0-9154-8e42e3c40709"
        with mock.patch.object(Path, "home", return_value=local.parents[1]):
            for kind in ("claude", "codex"):
                with self.assertRaisesRegex(self.resume.HistoryError, "is missing"):
                    self.resume.agent_command(kind, identity, None)
            for name in ("herdr-account", "claude", "codex"):
                (local / name).write_text("#!/bin/sh\n")
                (local / name).chmod(0o755)
            self.assertEqual(self.resume.agent_command("claude", identity, None)[:3],
                             [str(local / "herdr-account"), "claude", str(local / "claude")])
            self.assertEqual(self.resume.agent_command("codex", identity, "codex-review"),
                             [str(local / "codex"), "--herdr-review", "resume", identity])

    def test_resume_refuses_personal_at_a_cut_over_desk_before_core(self):
        root = Path(self.cwd)
        for desk in ("tooling", "other"):
            (root / "desks" / desk).mkdir(parents=True)
            (root / "desks" / desk / "DESK.md").write_text("# desk\n")
        (root / "xdg/desk").mkdir(parents=True)
        (root / "xdg/desk/accounts.json").write_text(json.dumps({"desks": {"tooling": {
            "accounts": ["hfs", "lovely"], "mode": "balance", "cutover": True}}}))
        for desk in ("tooling", "other"):
            closed = self.closed(None)
            closed["t1k"]["cwd"] = str(root / "desks" / desk)
            self.calls.clear()
            self.fake_core(closed, {})
            if desk == "tooling":
                with self.assertRaisesRegex(herdr_accounts.AccountRefused, "only on hfs or lovely"):
                    self.resume.resume("t1k")
                self.assertFalse(any(method == "terminal.run" for method, _ in self.calls))
            else:
                self.assertEqual(self.resume.resume("t1k"), {"terminal": "t9"})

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
