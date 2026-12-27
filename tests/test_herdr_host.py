import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

try:
    import yaml
except ImportError:  # Not on CI: the shell checks still run there.
    yaml = None


SPEC = importlib.util.spec_from_file_location(
    "herdr_host", Path(__file__).resolve().parents[1] / "deploy/herdr-host.py"
)
herdr_host = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(herdr_host)


class HerdrHostInstallTest(unittest.TestCase):
    def install_codex_templates(self, home: Path) -> dict:
        binary = home / ".local/bin"
        binary.mkdir(parents=True)
        hc = binary / "hc"
        hc.write_text("#!/bin/sh\nexit 0\n")
        hc.chmod(0o755)
        cli = home / ".local/share/herdr-tools/bin/codex"
        cli.parent.mkdir(parents=True)
        cli.write_text("#!/bin/sh\necho --no-daemon\n")
        cli.chmod(0o755)
        with patch.dict("os.environ", {"XDG_CONFIG_HOME": "", "XDG_DATA_HOME": ""}):
            herdr_host.base_paths(home)[2].mkdir(parents=True)
            herdr_host.install(home)
        templates = home / ".config/herdr-core/templates"
        commands = {}
        for name in ("codex", "codex-review", "codex-writer"):
            text = (templates / f"{name}.md").read_text()
            self.assertTrue(text.startswith("---\n"))
            # Herdr reads the value raw and hands it to sh -c, so the YAML value
            # and the raw text after "command: " must be the same line.
            raw = next(line for line in text.splitlines() if line.startswith("command: "))
            command = raw[len("command: "):]
            if yaml is not None:
                front = yaml.safe_load(text.split("---\n")[1])
                self.assertEqual(front["command"], command)
                self.assertEqual(front["description"], text.split("description: ")[1].split("\n")[0])
            commands[name] = command
        return commands

    def test_codex_templates_hold_a_shell_command_line(self):
        for prefix in ("home-", "home with space #x: "):
            with self.subTest(prefix=prefix), tempfile.TemporaryDirectory(prefix=prefix) as directory:
                home = Path(directory)
                wrapper = str(home / ".local/bin/codex")
                commands = self.install_codex_templates(home)
                self.assertEqual(shlex.split(commands["codex"]), [wrapper])
                self.assertEqual(shlex.split(commands["codex-review"]), [wrapper, "--herdr-review"])
                self.assertEqual(shlex.split(commands["codex-writer"]), [wrapper, "--herdr-writer"])
                self.assertNotIn('"', commands["codex-review"])

    def test_bare_provider_names_use_policy_through_installed_wrappers(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            self.install_codex_templates(home)
            cli_dir = home / ".local/share/herdr-tools/bin"
            (cli_dir / "claude").write_text("#!/bin/sh\nprintf 'claude started\\n'\n")
            (cli_dir / "claude").chmod(0o755)
            deploy = home / ".local/share/telegram-control"
            (deploy / ".last-update-check").touch()
            bin_dir = home / ".local/bin"
            tooling, other = home / "desks/tooling", home / "desks/other"
            for cwd in (tooling, other):
                cwd.mkdir(parents=True)
                (cwd / "DESK.md").touch()
            policy = home / ".config/desk/accounts.json"
            policy.parent.mkdir(parents=True)
            policy.write_text(json.dumps({"desks": {"tooling": {
                "accounts": ["hfs", "lovely"], "cutover": True,
            }}}))
            hc = bin_dir / "hc"
            reply = shlex.quote(json.dumps({"id": 1, "result": {"labels": {}}}))
            hc.write_text(f"#!/bin/sh\nprintf '%s\\n' {reply}\n")
            env = {"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin", "HC_TERMINAL_ID": "t3"}
            for provider, expected in (("claude", "claude started"), ("codex", "--no-daemon")):
                with self.subTest(provider=provider):
                    for cwd in (tooling, other):
                        result = subprocess.run(["sh", "-c", f"exec {provider}"], env=env, cwd=cwd,
                                                capture_output=True, text=True, timeout=15)
                        if cwd == tooling:
                            self.assertNotEqual(result.returncode, 0)
                            self.assertIn("only on hfs or lovely", result.stderr)
                            self.assertNotIn(expected, result.stdout)
                        else:
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertIn(expected, result.stdout)
            reply = shlex.quote(json.dumps({"id": 1, "result": {"labels": {"desk": str(tooling)}}}))
            hc.write_text(f"#!/bin/sh\nprintf '%s\\n' {reply}\n")
            result = subprocess.run(["codex"], env=env, cwd=other, capture_output=True, text=True, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("only on hfs or lovely", result.stderr)

    def test_template_command_runs_through_sh(self):
        with tempfile.TemporaryDirectory(prefix="dir with 'quote\" #: ") as directory:
            program = Path(directory) / "echo args"
            program.write_text('#!/bin/sh\nprintf "%s\\n" "$0" "$@"\n')
            program.chmod(0o755)
            line = herdr_host.template_command([str(program), "--herdr-review"])
            self.assertFalse(line.startswith(("'", '"')))
            output = subprocess.run(["sh", "-c", line], capture_output=True, text=True, check=True).stdout
            self.assertEqual(output.splitlines(), [str(program), "--herdr-review"])
        with self.assertRaises(ValueError):
            herdr_host.template_command(["/bin/codex\n--evil"])

    def test_install_keeps_relay_and_is_repeatable(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            binary = home / ".local/bin"
            binary.mkdir(parents=True)
            hc = binary / "hc"
            hc.write_text("#!/bin/sh\nexit 0\n")
            hc.chmod(0o755)
            cli = home / ".local/share/herdr-tools/bin/codex"
            cli.parent.mkdir(parents=True)
            cli.write_text("#!/bin/sh\necho --no-daemon\n")
            cli.chmod(0o755)

            with patch.dict("os.environ", {"XDG_CONFIG_HOME": "", "XDG_DATA_HOME": ""}):
                _, deploy, bridge = herdr_host.base_paths(home)
                bridge.mkdir(parents=True)
                relay = bridge / "herdr-relay.json"
                relay.write_text('{"hub":"trusted-hub"}')
                config_path = bridge / "config.json"
                config_path.write_text(json.dumps({
                    "handler_path": str(deploy / "app-abcdef0/on_message.py"), "other": "preserve",
                }))
                self.assertFalse(herdr_host.check(home)["tools"]["incoming_handler"])
                first = herdr_host.install(home)
                self.assertEqual(json.loads(config_path.read_text()), {
                    "handler_path": str(deploy / "app/on_message.py"), "other": "preserve",
                })
                self.assertTrue(all(first["tools"].values()))
                self.assertEqual(first, herdr_host.install(home))
                review = home / ".config/herdr-core/templates/codex-review.md"
                self.assertIn("--herdr-review", review.read_text())
                self.assertEqual(first["hub"], "trusted-hub")
                self.assertEqual(relay.read_text(), '{"hub":"trusted-hub"}')
                self.assertEqual((deploy / "app").resolve(), herdr_host.ROOT)
                skill = home / ".agents/skills/herdr-telegram-handoff/SKILL.md"
                self.assertIn("herdr-telegram link", skill.read_text())
                self.assertNotIn("{{TELEGRAM_CONTROL_ROOT}}", skill.read_text())
                self.assertEqual(first["skills"], {
                    "ok": True, "unrendered_skills": [], "legacy_skills": [],
                })

    def test_normal_command_installs_new_main_and_works_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            home = root / "home"
            deploy = home / ".local/share/telegram-control"
            deploy.mkdir(parents=True)
            repo = root / "upstream"
            repo.mkdir()
            env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME="", XDG_DATA_HOME="")
            binary = home / ".local/bin"
            binary.mkdir(parents=True)
            env["PATH"] = str(binary) + os.pathsep + env["PATH"]
            for name, body in (("hc", "exit 0"), ("systemctl", "exit 1")):
                (binary / name).write_text("#!/bin/sh\n" + body + "\n")
                (binary / name).chmod(0o755)
            codex = home / ".local/share/herdr-tools/bin/codex"
            codex.parent.mkdir(parents=True)
            codex.write_text("#!/bin/sh\necho --no-daemon\n")
            codex.chmod(0o755)

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo, env=env, text=True,
                                               stderr=subprocess.PIPE).strip()

            git("init", "-b", "main")
            git("config", "user.email", "host@example.test")
            git("config", "user.name", "Host test")
            for folder in ("deploy", "skills"):
                shutil.copytree(herdr_host.ROOT / folder, repo / folder)
            vendor = repo / "vendor/ai-accounts"
            vendor.mkdir(parents=True)
            (vendor / "README").touch()
            (repo / "telegram_control.py").touch()
            helper = repo / "herdr_telegram.py"
            helper.write_text("print('old')\n")
            git("add", ".")
            git("commit", "-m", "First release")
            first = deploy / "app-first"
            git("clone", str(repo), str(first))
            subprocess.run([sys.executable, str(first / "deploy/herdr-host.py"), "install"],
                           check=True, env=env, stdout=subprocess.PIPE)
            helper.write_text("import sys\nprint(sys.argv[1], sys.stdin.read())\n")
            git("commit", "-am", "Second release")
            revision = git("rev-parse", "HEAD")

            def invoke():
                return subprocess.run([str(binary / "herdr-telegram"), "new"], input="voice",
                                      text=True, capture_output=True, env=env, check=True)

            stale, current = deploy / ".download-killed", deploy / ".download-running"
            stale.mkdir()
            current.mkdir()
            os.utime(stale, (time.time() - 7200,) * 2)
            first_call = invoke()
            self.assertEqual(first_call.stdout, "new voice\n")
            # The update's git output stays out of the dispatched command's stderr.
            self.assertEqual(first_call.stderr, "")
            self.assertEqual((deploy / "app").resolve(), deploy / ("app-" + revision))
            self.assertFalse(stale.exists())
            self.assertTrue(current.exists())
            self.assertEqual(invoke().stderr, "")
            repo.rename(root / "offline")
            self.assertEqual(invoke().stderr, "")
            os.utime(deploy / ".last-update-check", (0, 0))
            result = invoke()
            self.assertEqual(result.stdout, "new voice\n")
            self.assertIn("Using the installed release", result.stderr)
            # A failed check is not retried on the next call.
            self.assertEqual(invoke().stderr, "")

    def test_update_borrows_installed_submodules_and_keeps_releases_independent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            home = root / "home"
            deploy = home / ".local/share/telegram-control"
            deploy.mkdir(parents=True)
            binary = home / ".local/bin"
            binary.mkdir(parents=True)
            env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME="", XDG_DATA_HOME="",
                       PATH=str(binary) + os.pathsep + os.environ["PATH"],
                       GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="protocol.file.allow",
                       GIT_CONFIG_VALUE_0="always", GIT_AUTHOR_NAME="Host test",
                       GIT_AUTHOR_EMAIL="host@example.test", GIT_COMMITTER_NAME="Host test",
                       GIT_COMMITTER_EMAIL="host@example.test")
            for name, body in (("hc", "exit 0"), ("systemctl", "exit 1")):
                (binary / name).write_text("#!/bin/sh\n" + body + "\n")
                (binary / name).chmod(0o755)
            codex = home / ".local/share/herdr-tools/bin/codex"
            codex.parent.mkdir(parents=True)
            codex.write_text("#!/bin/sh\necho --no-daemon\n")
            codex.chmod(0o755)

            def git(cwd, *args):
                return subprocess.check_output(["git", *args], cwd=cwd, env=env, text=True,
                                               stderr=subprocess.PIPE).strip()

            accounts = root / "ai-accounts"
            accounts.mkdir()
            git(accounts, "init", "-b", "main")
            (accounts / "README").write_text("accounts\n")
            git(accounts, "add", ".")
            git(accounts, "commit", "-m", "Accounts")
            repo = root / "upstream"
            repo.mkdir()
            git(repo, "init", "-b", "main")
            for folder in ("deploy", "skills"):
                shutil.copytree(herdr_host.ROOT / folder, repo / folder)
            (repo / "telegram_control.py").touch()
            helper = repo / "herdr_telegram.py"
            helper.write_text("print('old')\n")
            git(repo, "submodule", "--quiet", "add", str(accounts), "vendor/ai-accounts")
            git(repo, "add", ".")
            git(repo, "commit", "-m", "First release")
            first = deploy / "app-first"
            git(root, "clone", "--quiet", "--recurse-submodules", str(repo), str(first))
            subprocess.run([sys.executable, str(first / "deploy/herdr-host.py"), "install"],
                           check=True, env=env, capture_output=True)
            helper.write_text("print('new')\n")
            git(repo, "commit", "-am", "Second release")
            release = deploy / ("app-" + git(repo, "rev-parse", "HEAD"))

            result = subprocess.run([str(binary / "herdr-telegram")], text=True,
                                    capture_output=True, env=env, check=True)

            self.assertEqual((result.stdout, result.stderr), ("new\n", ""))
            self.assertEqual((deploy / "app").resolve(), release)
            self.assertEqual((release / "vendor/ai-accounts/README").read_text(), "accounts\n")
            self.assertEqual(list(deploy.glob(".download-*")), [])
            self.assertEqual(list(release.glob(".git/**/objects/info/alternates")), [])
            # The new release stands alone once the one it borrowed from is gone.
            shutil.rmtree(first)
            git(release, "fsck", "--no-progress")
            git(release / "vendor/ai-accounts", "fsck", "--no-progress")


class HerdrHostClaudeLauncherTest(unittest.TestCase):
    MARKER = "# Herdr managed Claude launcher"

    def host(self, directory: str) -> Path:
        home = Path(directory).resolve()
        binary = home / ".local/bin"
        binary.mkdir(parents=True)
        (binary / "hc").write_text("#!/bin/sh\nexit 0\n")
        (binary / "hc").chmod(0o755)
        cli = home / ".local/share/herdr-tools/bin/codex"
        cli.parent.mkdir(parents=True)
        cli.write_text("#!/bin/sh\necho --no-daemon\n")
        cli.chmod(0o755)
        return home

    def native_link(self, home: Path) -> Path:
        version = home / ".local/share/claude/versions/2.1.340"
        version.parent.mkdir(parents=True)
        version.write_text("#!/bin/sh\necho native\n")
        version.chmod(0o755)
        (home / ".local/bin/claude").symlink_to(version)
        return version

    def install(self, home: Path, config: str = "") -> dict:
        with patch.dict("os.environ", {"XDG_CONFIG_HOME": config, "XDG_DATA_HOME": ""}):
            herdr_host.base_paths(home)[2].mkdir(parents=True, exist_ok=True)
            return herdr_host.install(home)

    def installed_release(self, home: Path) -> Path:
        return (home / ".local/share/telegram-control/app").resolve()

    def test_native_link_without_account_routing_is_left_alone_and_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            home = self.host(directory)
            version = self.native_link(home)
            report = self.install(home)
            wrapper = home / ".local/bin/claude"
            self.assertTrue(wrapper.is_symlink())
            self.assertEqual(wrapper.readlink(), version)
            self.assertEqual(report["claude_launcher"], "native")
            self.assertTrue(report["tools"]["claude"])
            self.assertEqual(self.installed_release(home), herdr_host.ROOT)
            # The rest of the release is installed.
            self.assertTrue((home / ".local/bin/herdr-account").is_file())

    def test_native_link_with_account_routing_is_refused_with_the_reason(self):
        for routing in ("desk/accounts.json", "ai-accounts/accounts/work"):
            with self.subTest(routing=routing), tempfile.TemporaryDirectory() as directory:
                home = self.host(directory)
                self.native_link(home)
                configured = home / ".config" / routing
                if routing.endswith(".json"):
                    configured.parent.mkdir(parents=True)
                    configured.write_text("{}")
                else:
                    configured.mkdir(parents=True)
                with self.assertRaises(ValueError) as refused:
                    self.install(home)
                self.assertIn("native installer", str(refused.exception))
                self.assertIn(str(home / ".config" / routing.rsplit("/", 1)[0]), str(refused.exception))
                self.assertTrue((home / ".local/bin/claude").is_symlink())
                self.assertFalse((home / ".local/share/telegram-control/app").exists())

    def test_account_routing_is_found_when_xdg_config_home_is_elsewhere(self):
        for routing in ("xdg/desk/accounts.json", ".config/desk/accounts.json",
                        ".config/ai-accounts/accounts/work"):
            with self.subTest(routing=routing), tempfile.TemporaryDirectory() as directory:
                home = self.host(directory)
                self.native_link(home)
                configured = home / routing
                if routing.endswith(".json"):
                    configured.parent.mkdir(parents=True)
                    configured.write_text("{}")
                else:
                    configured.mkdir(parents=True)
                with self.assertRaises(ValueError) as refused:
                    self.install(home, str(home / "xdg"))
                self.assertIn("native installer", str(refused.exception))
                self.assertFalse((home / ".local/share/telegram-control/app").exists())

    def test_only_a_direct_link_to_a_runnable_version_is_native(self):
        def chain(home, version):
            middle = home / ".local/share/claude/current"
            middle.symlink_to(version)
            return middle

        def inner_link(home, version):
            inner = version.parent / "latest"
            inner.symlink_to(version)
            return inner

        def dangling(home, version):
            return version.parent / "9.9.9"

        def folder(home, version):
            (version.parent / "folder").mkdir()
            return version.parent / "folder"

        def not_executable(home, version):
            version.chmod(0o644)
            return version

        def through_a_missing_folder(home, version):
            return version.parent / "missing/.." / version.name

        def trailing_slash(home, version):
            return str(version) + "/"

        def through_a_linked_folder(home, version):
            alias = home / ".local/share/claude/alias"
            alias.symlink_to(version.parent)
            return alias / version.name

        def untidy(home, version):
            return str(version.parent) + "/./" + version.name

        for shape in (chain, inner_link, dangling, folder, not_executable, through_a_missing_folder,
                      trailing_slash, through_a_linked_folder, untidy):
            with self.subTest(shape=shape.__name__), tempfile.TemporaryDirectory() as directory:
                home = self.host(directory)
                version = self.native_link(home)
                wrapper = home / ".local/bin/claude"
                wrapper.unlink()
                os.symlink(shape(home, version), wrapper)
                with self.assertRaises(ValueError) as refused:
                    self.install(home)
                self.assertIn("Review the existing custom Claude launcher", str(refused.exception))
                self.assertFalse((home / ".local/share/telegram-control/app").exists())
        for folder in ("claude/versions", "claude"):
            # The exact spelling, but a folder on the way is a link to somewhere else.
            with self.subTest(linked_folder=folder), tempfile.TemporaryDirectory() as directory:
                home = self.host(directory)
                self.native_link(home)
                real = home / ".local/share" / folder
                real.rename(home / "elsewhere")
                real.symlink_to(home / "elsewhere")
                self.assertTrue(os.access(home / ".local/bin/claude", os.X_OK))
                with self.assertRaises(ValueError) as refused:
                    self.install(home)
                self.assertIn("Review the existing custom Claude launcher", str(refused.exception))
                self.assertFalse((home / ".local/share/telegram-control/app").exists())
        with tempfile.TemporaryDirectory() as directory:
            home = self.host(directory)
            self.native_link(home)
            wrapper = home / ".local/bin/claude"
            wrapper.unlink()
            wrapper.symlink_to("../share/claude/versions/2.1.340")
            self.assertEqual(self.install(home)["claude_launcher"], "native")
            self.assertEqual(str(wrapper.readlink()), "../share/claude/versions/2.1.340")

    def test_legacy_link_becomes_the_managed_launcher_and_keeps_its_target(self):
        with tempfile.TemporaryDirectory() as directory:
            home = self.host(directory)
            cli = home / ".local/share/herdr-tools/bin/claude"
            cli.write_text("#!/bin/sh\necho cli\n")
            (home / ".local/bin/claude").symlink_to(cli)
            report = self.install(home)
            wrapper = home / ".local/bin/claude"
            self.assertFalse(wrapper.is_symlink())
            self.assertIn(self.MARKER, wrapper.read_text())
            self.assertEqual(cli.read_text(), "#!/bin/sh\necho cli\n")
            self.assertEqual(report["claude_launcher"], "managed")

    def test_legacy_link_written_any_other_way_is_a_custom_launcher(self):
        with tempfile.TemporaryDirectory() as directory:
            home = self.host(directory)
            cli = home / ".local/share/herdr-tools/bin/claude"
            cli.write_text("#!/bin/sh\necho cli\n")
            wrapper = home / ".local/bin/claude"
            os.symlink(str(cli) + "/", wrapper)
            with self.assertRaises(ValueError) as refused:
                self.install(home)
            self.assertIn("Review the existing custom Claude launcher", str(refused.exception))
            self.assertEqual(os.readlink(wrapper), str(cli) + "/")
            wrapper.unlink()
            os.symlink("../share/herdr-tools/bin/claude", wrapper)
            self.assertEqual(self.install(home)["claude_launcher"], "managed")

    def test_managed_file_and_missing_launcher_install_the_managed_launcher(self):
        with tempfile.TemporaryDirectory() as directory:
            home = self.host(directory)
            self.assertEqual(self.install(home)["claude_launcher"], "managed")
            wrapper = home / ".local/bin/claude"
            wrapper.write_text("#!/bin/sh\n" + self.MARKER + "\nexec old\n")
            self.assertEqual(self.install(home)["claude_launcher"], "managed")
            self.assertIn("herdr-run.py claude", wrapper.read_text())

    def test_other_custom_launchers_are_refused(self):
        for kind in ("file", "link"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                home = self.host(directory)
                wrapper = home / ".local/bin/claude"
                if kind == "file":
                    wrapper.write_text("#!/bin/sh\nexec something\n")
                else:
                    # A link beside the native versions folder is not the native installer's.
                    target = home / ".local/share/claude/other/claude"
                    target.parent.mkdir(parents=True)
                    target.write_text("#!/bin/sh\n")
                    wrapper.symlink_to(target)
                before = wrapper.read_text()
                with self.assertRaises(ValueError) as refused:
                    self.install(home)
                self.assertIn("Review the existing custom Claude launcher", str(refused.exception))
                self.assertEqual(wrapper.read_text(), before)
                self.assertEqual(wrapper.is_symlink(), kind == "link")

    def test_failed_update_is_recorded_printed_once_and_cleared_by_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            home = self.host(str(root / "home"))
            deploy = home / ".local/share/telegram-control"
            deploy.mkdir(parents=True)
            binary = home / ".local/bin"
            (binary / "systemctl").write_text("#!/bin/sh\nexit 1\n")
            (binary / "systemctl").chmod(0o755)
            env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME="", XDG_DATA_HOME="")
            env["PATH"] = str(binary) + os.pathsep + env["PATH"]
            repo = root / "upstream"
            repo.mkdir()

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo, env=env, text=True,
                                               stderr=subprocess.PIPE).strip()

            git("init", "-b", "main")
            git("config", "user.email", "host@example.test")
            git("config", "user.name", "Host test")
            for folder in ("deploy", "skills"):
                shutil.copytree(herdr_host.ROOT / folder, repo / folder)
            (repo / "vendor/ai-accounts").mkdir(parents=True)
            (repo / "vendor/ai-accounts/README").touch()
            (repo / "telegram_control.py").touch()
            (repo / "herdr_telegram.py").write_text("print('ran')\n")
            git("add", ".")
            git("commit", "-m", "First release")
            first = deploy / "app-first"
            git("clone", str(repo), str(first))
            host_script = "deploy/herdr-host.py"
            subprocess.run([sys.executable, str(first / host_script), "install"],
                           check=True, env=env, stdout=subprocess.PIPE)
            git("commit", "--allow-empty", "-m", "Second release")
            revision = git("rev-parse", "HEAD")
            # Claude's native installer takes the launcher path on a host that routes accounts.
            (binary / "claude").unlink()
            self.native_link(home)
            policy = home / ".config/desk/accounts.json"
            policy.parent.mkdir(parents=True)
            policy.write_text("{}")
            failed = deploy / ".update-failed"

            def invoke():
                (deploy / ".last-update-check").unlink(missing_ok=True)
                return subprocess.run([str(binary / "herdr-telegram")], text=True,
                                      capture_output=True, env=env, check=True)

            def check():
                return subprocess.run([sys.executable, str(first / host_script), "check"],
                                      text=True, capture_output=True, env=env)

            self.assertEqual(check().returncode, 0)
            result = invoke()
            self.assertEqual(result.stdout, "ran\n")
            self.assertIn("Using the installed release", result.stderr)
            self.assertIn("native installer", result.stderr)
            record = json.loads(failed.read_text())
            self.assertEqual(record["revision"], revision)
            self.assertIn("native installer", record["error"])
            self.assertEqual(self.installed_release(home), first)
            reported = check()
            self.assertEqual(reported.returncode, 5)
            self.assertEqual(json.loads(reported.stdout)["update_failed"]["revision"], revision)
            self.assertIn("The last self-update failed", reported.stderr)
            # The retry fails the same way: recorded, not printed again.
            record["first_failed"] = "2026-01-01T00:00:00Z"
            failed.write_text(json.dumps(record))
            self.assertEqual(invoke().stderr, "")
            again = json.loads(failed.read_text())
            self.assertEqual(again["first_failed"], "2026-01-01T00:00:00Z")
            self.assertNotEqual(again["last_failed"], again["first_failed"])
            policy.unlink()
            result = invoke()
            self.assertEqual(result.stderr, "")
            self.assertEqual(self.installed_release(home), deploy / ("app-" + revision))
            self.assertFalse(failed.exists())
            self.assertTrue((binary / "claude").is_symlink())
            succeeded = check()
            self.assertEqual(succeeded.returncode, 0, succeeded.stderr)
            self.assertNotIn("update_failed", json.loads(succeeded.stdout))


class HerdrHostSkillCheckTest(unittest.TestCase):
    def make_skill(self, home, relative, name, text):
        folder = home / relative / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(text)
        return folder

    def test_reports_unrendered_and_legacy_skills(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            voice = self.make_skill(home, ".agents/skills", "telegram-voice-message",
                                    "run {{TELEGRAM_CONTROL_ROOT}}/agent_telegram.py\n")
            (home / ".claude/skills").mkdir(parents=True)
            (home / ".claude/skills/telegram-voice-message").symlink_to(voice)
            self.make_skill(home, ".claude/skills", "telegram-ask-owner", "rendered\n")
            self.make_skill(home, ".agents/skills", "herdr-telegram-handoff", "herdr-telegram\n")
            self.make_skill(home, ".agents/skills", "other", "Hello {{name}}\n")
            (home / ".agents/skills/telegram-empty").mkdir()

            self.assertEqual(herdr_host.skill_findings(home), {
                "ok": False,
                "unrendered_skills": [
                    "~/.agents/skills/other/SKILL.md",
                    "~/.agents/skills/telegram-voice-message/SKILL.md",
                    "~/.claude/skills/telegram-voice-message/SKILL.md",
                ],
                "legacy_skills": ["telegram-ask-owner", "telegram-empty", "telegram-voice-message"],
            })

    def test_clean_or_missing_skill_folders_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.assertTrue(herdr_host.skill_findings(home)["ok"])
            self.make_skill(home, ".agents/skills", "herdr-telegram-handoff", "herdr-telegram\n")
            (home / ".claude/skills").mkdir(parents=True)
            (home / ".claude/skills/dangling").symlink_to(home / "missing")
            self.assertEqual(herdr_host.skill_findings(home), {
                "ok": True, "unrendered_skills": [], "legacy_skills": [],
            })

    def run_command(self, home, command):
        env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME="", XDG_DATA_HOME="")
        return subprocess.run(
            [sys.executable, str(herdr_host.ROOT / "deploy/herdr-host.py"), command,
             "--home", str(home)],
            capture_output=True, text=True, env=env,
        )

    def test_check_exit_code_reports_skills_without_hiding_tool_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            # Tools missing: exit 1 as before, with the skills still reported.
            self.make_skill(home, ".agents/skills", "telegram-text-update", "{{X}}\n")
            result = self.run_command(home, "check")
            self.assertEqual(result.returncode, 1, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["skills"]["legacy_skills"], ["telegram-text-update"])

            # All tools present: the skill finding alone fails the check with 3.
            info = {"checkout": "x", "tools": {"hc": True}, "skills": herdr_host.skill_findings(home)}
            with patch.object(herdr_host, "check", return_value=info), \
                    patch.object(sys, "argv", ["herdr-host.py", "check", "--home", str(home)]), \
                    patch("sys.stdout"), patch("sys.stderr") as stderr:
                self.assertEqual(herdr_host.main(), 3)
            self.assertIn("telegram-text-update", "".join(
                call.args[0] for call in stderr.write.call_args_list))

            # The same findings never fail install's exit code.
            with patch.object(herdr_host, "install", return_value=info), \
                    patch.object(sys, "argv", ["herdr-host.py", "install", "--home", str(home)]), \
                    patch("sys.stdout"):
                self.assertEqual(herdr_host.main(), 0)


class HerdrHostTerminalPathTest(unittest.TestCase):
    """The hc server's PATH is what every terminal it starts inherits."""

    def fake_hc(self, home: Path, body: str) -> None:
        hc = home / ".local/bin/hc"
        hc.parent.mkdir(parents=True, exist_ok=True)
        hc.write_text("#!/bin/sh\n" + body + "\n")
        hc.chmod(0o755)

    def test_reports_a_server_path_without_local_bin(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            local_bin = str(home / ".local/bin")
            self.fake_hc(home, "printf '%s\\n' /usr/local/bin:/usr/bin:/bin /usr/local/bin/claude /usr/bin/codex")
            self.assertEqual(herdr_host.terminal_path(home), {
                "ok": False, "checked": True, "local_bin": local_bin,
                "server_path": "/usr/local/bin:/usr/bin:/bin",
                "providers": {"claude": "/usr/local/bin/claude", "codex": "/usr/bin/codex"},
            })
            self.fake_hc(home, f"printf '%s\\n' {local_bin}:/usr/bin:/bin {local_bin}/claude {local_bin}/codex")
            self.assertTrue(herdr_host.terminal_path(home)["ok"])

    def test_missing_or_unreachable_server_is_unchecked_not_failed(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.assertEqual(herdr_host.terminal_path(home), {"ok": True, "checked": False})
            self.fake_hc(home, "echo 'core not running' >&2; exit 1")
            self.assertEqual(herdr_host.terminal_path(home), {"ok": True, "checked": False})
            self.fake_hc(home, "exit 0")
            self.assertEqual(herdr_host.terminal_path(home), {"ok": True, "checked": False})

    def test_finding_fails_check_with_4_but_never_install(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            info = {"checkout": "x", "tools": {"hc": True}, "skills": {"ok": True},
                    "terminal_path": {"ok": False, "checked": True,
                                      "local_bin": str(home / ".local/bin"), "server_path": "/usr/bin"}}
            with patch.object(herdr_host, "check", return_value=info), \
                    patch.object(sys, "argv", ["herdr-host.py", "check", "--home", str(home)]), \
                    patch("sys.stdout"), patch("sys.stderr") as stderr:
                self.assertEqual(herdr_host.main(), 4)
            self.assertIn("through " + str(home / ".local/bin"), "".join(
                call.args[0] for call in stderr.write.call_args_list))
            with patch.object(herdr_host, "install", return_value=info), \
                    patch.object(sys, "argv", ["herdr-host.py", "install", "--home", str(home)]), \
                    patch("sys.stdout"):
                self.assertEqual(herdr_host.main(), 0)


RUN_SPEC = importlib.util.spec_from_file_location(
    "herdr_run", Path(__file__).resolve().parents[1] / "deploy/herdr-run.py"
)
herdr_run = importlib.util.module_from_spec(RUN_SPEC)
RUN_SPEC.loader.exec_module(herdr_run)


class HerdrRunPathTest(unittest.TestCase):
    def test_local_bin_goes_first_once(self):
        home = Path("/home/someone")
        with patch.object(herdr_run, "HOMEBREW_BIN", Path("/nonexistent/homebrew/bin")):
            self.assertEqual(herdr_run.launch_path("/usr/bin:/bin", home),
                             "/home/someone/.local/bin:/usr/bin:/bin")
            self.assertEqual(herdr_run.launch_path("/usr/bin:/home/someone/.local/bin::/bin", home),
                             "/home/someone/.local/bin:/usr/bin:/bin")

    def test_homebrew_goes_last_only_when_installed_and_missing(self):
        home = Path("/home/someone")
        with tempfile.TemporaryDirectory() as brew, patch.object(herdr_run, "HOMEBREW_BIN", Path(brew)):
            self.assertEqual(herdr_run.launch_path("/usr/bin:/bin", home),
                             f"/home/someone/.local/bin:/usr/bin:/bin:{brew}")
            # A PATH that already names it keeps its own order.
            self.assertEqual(herdr_run.launch_path(f"/venv/bin:{brew}:/usr/bin", home),
                             f"/home/someone/.local/bin:/venv/bin:{brew}:/usr/bin")

    def test_failure_is_new_when_its_revision_or_its_error_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            failed = Path(directory) / ".update-failed"
            self.assertTrue(herdr_run.record_failure(failed, "a" * 40, "first reason", 0))
            self.assertFalse(herdr_run.record_failure(failed, "a" * 40, "first reason", 60))
            self.assertEqual(json.loads(failed.read_text()), {
                "revision": "a" * 40, "error": "first reason",
                "first_failed": "1970-01-01T00:00:00Z", "last_failed": "1970-01-01T00:01:00Z",
            })
            # Another reason for the same revision is another failure, and so is another revision.
            self.assertTrue(herdr_run.record_failure(failed, "a" * 40, "second reason", 120))
            self.assertEqual(json.loads(failed.read_text())["first_failed"], "1970-01-01T00:02:00Z")
            self.assertTrue(herdr_run.record_failure(failed, "b" * 40, "second reason", 180))
            self.assertTrue(herdr_run.record_failure(failed, None, "second reason", 240))
            failed.write_text("not json")
            self.assertTrue(herdr_run.record_failure(failed, None, "second reason", 300))
            self.assertEqual(list(failed.parent.iterdir()), [failed])

    def test_refused_restart_request_is_recorded_with_its_reason_and_printed_once(self):
        with tempfile.TemporaryDirectory() as directory:
            deploy = Path(directory)
            app = deploy / "app"
            app.mkdir()
            (app / "telegram_control.py").write_text(
                "import sys\nprint('receiver restart refused', file=sys.stderr)\nsys.exit(3)\n")
            restart = deploy / ".receiver-reload-pending"
            restart.touch()
            revision = "a" * 40
            script = (f"import importlib.util, sys\n"
                      f"spec = importlib.util.spec_from_file_location('run', {str(RUN_SPEC.origin)!r})\n"
                      "run = importlib.util.module_from_spec(spec); spec.loader.exec_module(run)\n"
                      f"run.main_revision = lambda app: {revision!r}\n"
                      f"run.git = lambda *a, **k: {revision!r}\n"
                      "try:\n    run.refresh(run.Path(sys.argv[1]))\n"
                      "except ValueError as exc:\n    print('raised', exc)\n")

            def refresh():
                return subprocess.run([sys.executable, "-c", script, str(deploy)],
                                      capture_output=True, text=True, check=True)

            first = refresh()
            self.assertIn("raised restart request exited 3: receiver restart refused", first.stdout)
            self.assertEqual(first.stderr, "")
            record = json.loads((deploy / ".update-failed").read_text())
            self.assertEqual((record["revision"], record["error"]),
                             (revision, "restart request exited 3: receiver restart refused"))
            # The pending restart is tried again at once, and the same refusal stays quiet.
            again = refresh()
            self.assertEqual((again.stdout, again.stderr), ("", ""))
            self.assertTrue(restart.exists())
            (app / "telegram_control.py").write_text("")
            self.assertEqual((refresh().stdout, refresh().stderr), ("", ""))
            self.assertFalse(restart.exists())
            self.assertFalse((deploy / ".update-failed").exists())

    def test_dispatched_command_runs_with_local_bin_on_path(self):
        launched = {}

        def execv(program, argv):
            launched.update(program=program, path=os.environ["PATH"])

        with tempfile.TemporaryDirectory() as directory, \
                patch.dict("os.environ", {"HOME": directory, "PATH": "/usr/bin:/bin"}), \
                patch.object(herdr_run, "HOMEBREW_BIN", Path(directory)), \
                patch.object(herdr_run, "refresh"), \
                patch.object(herdr_run.os, "execv", execv), \
                patch.object(sys, "argv", ["herdr-run.py", "herdr-spawn", "--name", "x"]):
            herdr_run.main()
            self.assertEqual(launched["path"], f"{directory}/.local/bin:/usr/bin:/bin:{directory}")
            self.assertTrue(launched["program"].endswith("skills/herdr-session/scripts/herdr-spawn"))
