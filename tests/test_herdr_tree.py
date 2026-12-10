from tests import live_manager_guard  # noqa: F401
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "skills/herdr-session/scripts/herdr-tree"
LOADER = SourceFileLoader("herdr_tree", str(SCRIPT))
MODULE = module_from_spec(spec_from_loader(LOADER.name, LOADER))
LOADER.exec_module(MODULE)


class HerdrTreeTest(unittest.TestCase):
    def test_closed_entries_keep_title_timestamp_and_logical_parent(self):
        terminals = [
            {"address": "peer/t1", "state": "finished", "title": "Planning", "finished_ms": 60000},
            {"address": "peer/t2", "state": "finished", "title": "Draft", "finished_ms": 120000,
             "labels": {"agent.parent": "t1", "agent.space_name": "Project", "agent.tab_name": "Spec",
                        "agent.kind": "codex", "agent.session": "019ac347-ffff-7123-8000-001122334455"}},
        ]
        self.assertEqual(list(MODULE.tree_lines(terminals)), [
            "peer/t1  Planning  [closed 1970-01-01 00:01 UTC, session ID unavailable]",
            "  peer/t2  Project / Spec — Draft  [closed 1970-01-01 00:02 UTC]",
        ])

    def test_spawn_timestamp_disambiguates_cross_machine_addresses(self):
        rows = [{"address": "t1", "created_ms": 1}, {"address": "peer/t1", "created_ms": 2},
                {"address": "peer/t2", "created_ms": 3, "labels": {"spawned-by": "t1"}},
                {"address": "peer/t3", "created_ms": 4,
                 "labels": {"spawned-by": "t1", "spawned-by-created-ms": "1"}}]
        self.assertEqual(list(MODULE.tree_lines(rows)), ["t1", "  peer/t3", "peer/t1", "peer/t2"])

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
