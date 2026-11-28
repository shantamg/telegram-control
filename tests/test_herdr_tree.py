from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "skills/herdr-session/scripts/herdr-tree"
LOADER = SourceFileLoader("herdr_tree", str(SCRIPT))
MODULE = module_from_spec(spec_from_loader(LOADER.name, LOADER))
LOADER.exec_module(MODULE)


class HerdrTreeTest(unittest.TestCase):
    def test_nested_and_remote_parents_and_orphans(self):
        terminals = [
            {"address": "t3", "parent": "t2"},
            {"address": "t1", "where": "Lovely / Parent", "status": "idle"},
            {"address": "t2", "parent": "t1", "name": "child"},
            {"address": "t4", "parent": "missing"},
            {"address": "peer/t1"},
            {"address": "peer/t2", "parent": "t1"},
            {"address": "peer/t3", "parent": "peer/t2"},
        ]
        self.assertEqual(list(MODULE.tree_lines(terminals)), [
            "t1  Lovely / Parent  [idle]",
            "  t2  child",
            "    t3",
            "t4",
            "peer/t1",
            "  peer/t2",
            "    peer/t3",
        ])
