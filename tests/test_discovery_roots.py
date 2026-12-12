from tests import live_manager_guard  # noqa: F401
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import discovery
from durable_store import StoreError


class DiscoveryRootsTests(unittest.TestCase):
    """The roots are the allow-list of bindable folders: only a readable config may widen them to home."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(os.path.realpath(directory.name)) / "home"
        self.narrow = self.home / "work"
        self.narrow.mkdir(parents=True)
        self.config = self.home / "config" / "config.json"
        self.config.parent.mkdir()
        for patcher in (
            patch.object(discovery.bridge, "CONFIG_PATH", self.config),
            patch.object(Path, "home", return_value=self.home),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, value):
        self.config.write_text(value if isinstance(value, str) else json.dumps(value))

    def refused(self):
        with self.assertRaises(StoreError) as caught:
            discovery.load_discovery_roots()
        return str(caught.exception)

    def test_a_valid_config_keeps_its_roots_and_home_is_the_default_without_the_key(self):
        self.write({"chat_id": 1})
        self.assertEqual(discovery.load_discovery_roots(), [self.home])
        self.write({"discovery_roots": [str(self.narrow)]})
        self.assertEqual(discovery.load_discovery_roots(), [self.narrow])
        self.write({"discovery_roots": [str(self.narrow), "relative", str(self.home / "missing")]})
        self.assertEqual(discovery.load_discovery_roots(), [self.narrow])

    def test_an_absent_config_refuses(self):
        self.assertIn("not paired", self.refused())

    def test_a_config_that_cannot_be_read_refuses(self):
        self.write('{"discovery_roots": ["' + str(self.narrow) + '"]')
        self.assertIn(str(self.config), self.refused())
        self.write([str(self.narrow)])
        self.assertIn("JSON object", self.refused())
        if os.geteuid() != 0:
            self.write({"discovery_roots": [str(self.narrow)]})
            self.config.chmod(0o000)
            self.addCleanup(self.config.chmod, 0o600)
            self.assertIn(str(self.config), self.refused())

    def test_roots_of_the_wrong_shape_refuse(self):
        for value in (str(self.narrow), [], [""], [str(self.narrow), 7], {"path": str(self.narrow)}, False, 0, None):
            with self.subTest(value=value):
                self.write({"discovery_roots": value})
                self.assertIn("discovery_roots", self.refused())


if __name__ == "__main__":
    unittest.main()
