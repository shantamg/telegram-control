from tests import live_manager_guard  # noqa: F401
import contextlib
import copy
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "skills/herdr-session/scripts/herdr-show"
LOADER = SourceFileLoader("herdr_show", str(SCRIPT))
MODULE = module_from_spec(spec_from_loader(LOADER.name, LOADER))
LOADER.exec_module(MODULE)


class HerdrShowTest(unittest.TestCase):
    def test_first_remote_session_initializes_its_layout(self):
        results = (
            [{"result": {"address": "test-peer/t7", "cwd": "/home/test", "name": "first"}}],
            [{"result": {"version": 0, "value": None}}],
            [{"result": {"version": 1}}],
        )
        output = io.StringIO()
        with patch.object(MODULE, "rpc", side_effect=results) as rpc, patch(
            "sys.argv", ["herdr-show", "test-peer/t7"]
        ), contextlib.redirect_stdout(output):
            MODULE.main()

        method, params = rpc.call_args.args[0][0]
        self.assertEqual(method, "doc.set")
        self.assertEqual(params["version"], 0)
        self.assertEqual(params["on"], "test-peer")
        space, = params["value"]["spaces"]
        self.assertEqual(space["folder"], "/home/test")
        tab, = space["tabs"]
        self.assertEqual(tab["name"], "first")
        self.assertTrue(MODULE.contains(space, "t7"))
        self.assertTrue(json.loads(output.getvalue())["shown"])

    def layout(self):
        return {"spaces": [
            {"id": "sp-first", "name": "Herdr", "tabs": []},
            {"id": "sp-lovely", "name": "Lovely", "tabs": [
                {"id": "tb-parent", "name": "Orchestrator", "root": {
                    "type": "row", "children": [
                        {"id": "pb-parent", "type": "block", "content": {"terminal": "t1n"}},
                        {"id": "pb-split", "type": "block", "content": {"terminal": "t1o"}},
                    ],
                }},
            ]},
        ]}

    def run_show(self, layout, *args, address="t1p", conflict_layout=None):
        results = [
            [{"result": {"address": address, "cwd": "/test", "name": "child"}}],
            [{"result": {"version": 1, "value": copy.deepcopy(layout)}}],
        ]
        if conflict_layout is not None:
            results.extend([
                [{"error": {"message": "conflict", "data": {"kind": "conflict"}}}],
                [{"result": {"version": 2, "value": copy.deepcopy(conflict_layout)}}],
            ])
        results.append([{"result": {"version": 3}}])
        output = io.StringIO()
        with patch.object(MODULE, "rpc", side_effect=results) as rpc, patch.object(
            MODULE.shutil, "which", return_value="/test/herdr-app"
        ), patch.object(MODULE.subprocess, "run") as app, patch(
            "sys.argv", ["herdr-show", address, *args]
        ), contextlib.redirect_stdout(output):
            MODULE.main()
        app.assert_not_called()
        return json.loads(output.getvalue()), [call.args[0][0] for call in rpc.call_args_list]

    def test_inherits_space_of_parent_in_nested_pane_and_preserves_tab_name(self):
        result, calls = self.run_show(self.layout(), "--inherit-from", "t1o", "--tab", "Fix booking")
        self.assertEqual(result["space"], "Lovely")
        first, lovely = calls[-1][1]["value"]["spaces"]
        self.assertEqual(first["tabs"], [])
        self.assertEqual(lovely["tabs"][-1]["name"], "Fix booking")
        self.assertTrue(MODULE.contains(lovely["tabs"][-1], "t1p"))

    def test_explicit_space_moves_whole_existing_tab_without_recreating_panes(self):
        layout = self.layout()
        original = copy.deepcopy(layout["spaces"][1]["tabs"][0])
        result, calls = self.run_show(layout, "--space", "Herdr", address="t1o")
        self.assertTrue(result["changed"])
        first, lovely = calls[-1][1]["value"]["spaces"]
        self.assertEqual(first["tabs"], [original])
        self.assertEqual(lovely["tabs"], [])

    def test_explicit_space_overrides_parent_and_same_space_is_idempotent(self):
        result, calls = self.run_show(self.layout(), "--space", "Herdr", "--inherit-from", "t1n")
        self.assertEqual(result["space"], "Herdr")
        result, calls = self.run_show(self.layout(), "--space", "Lovely", address="t1n")
        self.assertFalse(result["changed"])
        self.assertEqual([method for method, _ in calls], ["terminal.get", "doc.get"])

    def test_remote_parent_must_be_on_same_machine(self):
        for parent, space in [("t1n", "Herdr"), ("other/t1n", "Herdr"), ("peer/t1n", "Lovely")]:
            with self.subTest(parent=parent):
                result, calls = self.run_show(self.layout(), "--inherit-from", parent, address="peer/t1p")
                self.assertEqual(result["space"], space)
                self.assertEqual(calls[-1][1]["on"], "peer")

    def test_recomputes_parent_space_when_layout_version_changes(self):
        original = self.layout()
        changed = copy.deepcopy(original)
        changed["spaces"][0]["tabs"].append(changed["spaces"][1]["tabs"].pop())
        result, calls = self.run_show(original, "--inherit-from", "t1n", conflict_layout=changed)
        self.assertEqual(result["space"], "Herdr")
        self.assertEqual(calls[-1][1]["version"], 2)
        self.assertEqual(len(calls[-1][1]["value"]["spaces"][0]["tabs"]), 2)
