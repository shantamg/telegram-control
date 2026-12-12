from tests import live_manager_guard  # noqa: F401
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location(
    "codex_plugin_trust", Path(__file__).resolve().parents[1] / "deploy/codex-plugin-trust.py"
)
trust = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(trust)

PSTACK_HOOK = {
    "type": "command",
    "command": "\"${CLAUDE_PLUGIN_ROOT}/hooks/run-hook.cmd\" session-start",
    "commandWindows": "C:\\Windows\\System32\\cmd.exe /d /c run-hook.cmd session-start",
    "async": False,
}
KEY = "pstack@open-pstack:hooks/hooks.json:session_start:0:0"


class CodexPluginTrustTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.home = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def plugin(self, marketplace, name, version, script="echo hi\n"):
        root = self.home / "plugins/cache" / marketplace / name / version
        (root / "hooks").mkdir(parents=True)
        (root / "hooks/hooks.json").write_text(json.dumps(
            {"hooks": {"SessionStart": [{"matcher": "startup|clear|compact", "hooks": [PSTACK_HOOK]}]}}))
        (root / "hooks/run-hook.cmd").write_text(script)
        return root

    def config(self, text):
        (self.home / "config.toml").write_text(text)

    def read(self):
        return (self.home / "config.toml").read_text()

    def test_declaration_hash_matches_a_record_codex_wrote(self):
        self.assertEqual(
            trust.declaration_hash("session_start", "startup|clear|compact", PSTACK_HOOK),
            "sha256:62acbaff2b2f55f41971e21a164990aaa53c96919baa0a5eae2eb5db73b9e6e6")

    def test_update_refreshes_only_pstack_and_keeps_the_rest(self):
        self.plugin("open-pstack", "pstack", "1.21.0")
        newest = self.plugin("open-pstack", "pstack", "1.22.0", script="echo new\n")
        self.plugin("other-market", "other", "1.0.0")
        self.config('model = "x"\n\n[hooks.state."%s"]\ntrusted_hash = "sha256:old"\n'
                    'trusted_content_hash = "sha256:old"\nenabled = true\n\n[tui]\nalternate = 1\n' % KEY)
        self.assertEqual(trust.refresh(self.home, check=False), [KEY])
        text = self.read()
        self.assertIn(f'trusted_content_hash = "{trust.bundle_hash(newest)}"', text)
        self.assertIn("enabled = true", text)
        self.assertIn('model = "x"', text)
        self.assertIn("[tui]\nalternate = 1", text)
        self.assertNotIn("other@", text)
        self.assertTrue((self.home / ("config.toml" + trust.BACKUP)).is_file())
        self.assertEqual(trust.refresh(self.home, check=False), [])

    def test_first_install_adds_a_record_and_disabled_hooks_stay_untouched(self):
        self.plugin("open-pstack", "pstack", "1.22.0")
        self.config('model = "x"\n')
        self.assertEqual(trust.refresh(self.home, check=False), [KEY])
        self.assertIn(f'[hooks.state."{KEY}"]', self.read())
        self.config('[hooks.state."%s"]\ntrusted_hash = "sha256:old"\nenabled = false\n' % KEY)
        self.assertEqual(trust.refresh(self.home, check=False), [])
        self.assertIn('trusted_hash = "sha256:old"', self.read())

    def test_check_mode_writes_nothing(self):
        self.plugin("open-pstack", "pstack", "1.22.0")
        self.config('model = "x"\n')
        self.assertEqual(trust.refresh(self.home, check=True), [KEY])
        self.assertEqual(self.read(), 'model = "x"\n')


if __name__ == "__main__":
    unittest.main()
