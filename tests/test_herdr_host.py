import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
import tempfile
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

            self.assertEqual(invoke().stdout, "new voice\n")
            self.assertEqual((deploy / "app").resolve(), deploy / ("app-" + revision))
            self.assertEqual(invoke().stderr, "")
            repo.rename(root / "offline")
            self.assertEqual(invoke().stderr, "")
            os.utime(deploy / ".last-update-check", (0, 0))
            result = invoke()
            self.assertEqual(result.stdout, "new voice\n")
            self.assertIn("Using the installed release", result.stderr)
