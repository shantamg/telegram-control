from tests import live_manager_guard  # noqa: F401
import argparse
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

import on_message
import telegram_control
from durable_store import DurableStore, ForumRegistrationConflict, StoreError


CODEX_ONLY = {"claude": None, "codex": "/bin/codex"}


class ForumRegistrationStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name).resolve()
        self.store = DurableStore(self.root / "controller.sqlite3")
        self.folder = self.root / "water"
        self.folder.mkdir()

    def tearDown(self):
        self.store.close()
        self.temporary_directory.cleanup()

    def register(self, name="Water", folder=None, **extra):
        return self.store.register_forum_project(
            display_name=name, project_path=str(folder or self.folder), **extra
        )

    def test_unpinned_registration_matches_the_exact_title_only(self):
        self.register()
        self.assertEqual(
            self.store.registered_project_for_forum(chat_id=-1001, display_name="  water ")["project_path"],
            str(self.folder),
        )
        self.assertIsNone(self.store.registered_project_for_forum(chat_id=-1001, display_name="Water 2"))

    def test_a_pinned_registration_matches_its_chat_and_not_a_lookalike(self):
        self.register(chat_id=-1001)
        self.assertIsNotNone(self.store.registered_project_for_forum(chat_id=-1001, display_name="Renamed"))
        self.assertIsNone(self.store.registered_project_for_forum(chat_id=-1002, display_name="Water"))

    def test_a_folder_already_bound_to_another_forum_is_not_offered(self):
        self.register()
        self.store.authorize_and_bind_forum_workspace(
            chat_id=-1009, display_name="Other", project_path=str(self.folder),
            working_directory=str(self.folder), git_repository_root=None, provider="codex",
        )
        self.assertIsNone(self.store.registered_project_for_forum(chat_id=-1001, display_name="Water"))

    def test_binding_pins_the_chat_and_a_bound_registration_cannot_be_moved(self):
        self.register()
        self.assertTrue(self.store.mark_forum_registration_bound(
            chat_id=-1001, display_name="Water", project_path=str(self.folder)))
        self.assertEqual(self.store.forum_registrations()[0]["chat_id"], -1001)
        self.assertIsNone(self.store.registered_project_for_forum(chat_id=-1002, display_name="Water"))
        other = self.root / "elsewhere"
        other.mkdir()
        with self.assertRaises(StoreError):
            self.register(folder=other)
        # Registering the same thing again keeps the pin.
        self.assertEqual(self.register()["chat_id"], -1001)

    def test_a_confirmed_bind_refuses_a_registration_pinned_to_another_chat(self):
        snapshot = self.register()
        self.store.authorize_and_bind_forum_workspace(
            chat_id=-1001, display_name="Water", project_path=str(self.folder),
            working_directory=str(self.folder), git_repository_root=None, provider="codex",
            registration=snapshot,
        )
        self.assertEqual(self.store.forum_registrations()[0]["chat_id"], -1001)
        with self.assertRaises(ForumRegistrationConflict):
            self.store.authorize_and_bind_forum_workspace(
                chat_id=-1002, display_name="Water", project_path=str(self.folder),
                working_directory=str(self.folder), git_repository_root=None, provider="codex",
                registration=snapshot,
            )
        self.assertIsNone(self.store.resolve_forum_workspace(-1002))
        self.assertIsNone(self.store.resolve_surface_binding(-1002, None))

    def test_a_confirmed_bind_refuses_a_registration_changed_since_the_prompt(self):
        snapshot = self.register()
        other = self.root / "elsewhere"
        other.mkdir()
        self.register(folder=other, replace=True)
        with self.assertRaises(ForumRegistrationConflict):
            self.store.authorize_and_bind_forum_workspace(
                chat_id=-1001, display_name="Water", project_path=str(self.folder),
                working_directory=str(self.folder), git_repository_root=None, provider="codex",
                registration=snapshot,
            )
        self.assertIsNone(self.store.resolve_forum_workspace(-1001))
        self.assertIsNone(self.store.forum_registrations()[0]["chat_id"])

    def test_removing_the_group_clears_its_registration_pin(self):
        snapshot = self.register()
        workspace, _ = self.store.authorize_and_bind_forum_workspace(
            chat_id=-1001, display_name="Water", project_path=str(self.folder),
            working_directory=str(self.folder), git_repository_root=None, provider="codex",
            registration=snapshot,
        )
        self.store.teardown_forum_workspace(
            chat_id=-1001, forum_binding_id=workspace.forum_binding_id,
            delete_operation_prefix="test:teardown",
        )
        self.assertIsNone(self.store.forum_registrations()[0]["chat_id"])
        self.assertIsNotNone(self.store.registered_project_for_forum(chat_id=-1002, display_name="Water"))

    def test_re_pointing_an_unbound_registration_needs_replace(self):
        self.register()
        other = self.root / "elsewhere"
        other.mkdir()
        with self.assertRaises(StoreError):
            self.register(folder=other)
        with self.assertRaises(StoreError):
            self.register(chat_id=-1005)
        self.assertEqual(self.store.forum_registrations()[0]["project_path"], str(self.folder))
        self.register()  # repeating it unchanged is fine
        self.assertEqual(self.register(folder=other, replace=True)["project_path"], str(other))

    def test_names_with_control_or_bidi_characters_are_refused(self):
        for name in ("Wa\x00ter", "Wa\nter", "Wa\x7fter", "Wa\x85ter", "Wa\u202eter", "Wa\u2066ter", "Wa\u200fter"):
            with self.subTest(name=repr(name)), self.assertRaises(StoreError):
                self.register(name=name)
        self.assertEqual(self.store.forum_registrations(), [])

    def test_invalid_registrations_are_refused(self):
        for bad in ({"name": ""}, {"folder": "relative/path"}, {"provider": "gpt"}, {"chat_id": 5}):
            with self.subTest(bad=bad), self.assertRaises(StoreError):
                self.register(**bad)


class ForumRegistrationHandlerTests(unittest.TestCase):
    """The owner's paths to a registered group's bind: add the bot, or a bare /bind."""

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name).resolve()
        self.database_path = self.root / "controller.sqlite3"
        self.folder = self.root / "water"
        self.folder.mkdir()
        with DurableStore(self.database_path) as store:
            store.register_forum_project(display_name="Water", project_path=str(self.folder))
        self.environment = {
            "TELEGRAM_CONTROL_DB": str(self.database_path),
            "TELEGRAM_CONTROL_JOB_ID": "1",
            "TELEGRAM_CHAT_ID": "-100777",
            "TELEGRAM_CHAT_TYPE": "supergroup",
            "TELEGRAM_CHAT_TITLE": "Water",
            "TELEGRAM_MESSAGE_THREAD_ID": "1",
            "TELEGRAM_FROM_ID": "123",
            "TELEGRAM_BOT_USERNAME": "examplebot",
            "TELEGRAM_CONTROL_SETTINGS_JSON": "{}",
        }
        patches = [
            mock.patch.dict(os.environ, self.environment, clear=False),
            mock.patch.object(on_message.provider_adapters, "provider_availability", return_value=CODEX_ONLY),
            mock.patch.object(on_message.discovery, "load_discovery_roots", return_value=[self.root]),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def outbox_texts(self):
        with DurableStore(self.database_path) as store:
            rows = store.connection.execute(
                "SELECT params_json FROM outbox_messages WHERE method = 'sendMessage' ORDER BY message_id"
            ).fetchall()
        return [json.loads(row["params_json"])["text"] for row in rows]

    def bind_action(self):
        with DurableStore(self.database_path) as store:
            row = store.connection.execute(
                "SELECT token, payload_json FROM callback_actions WHERE action_type = 'authorize_bind_forum'"
            ).fetchone()
        return row

    def tap(self, token, update_id=11, chat_id=-100777):
        update = {
            "update_id": update_id,
            "callback_query": {
                "id": f"callback-{update_id}",
                "from": {"id": 123, "username": "owner"},
                "data": f"a:{token}",
                "message": {
                    "message_id": 700,
                    "message_thread_id": 1,
                    "chat": {"id": chat_id, "type": "supergroup", "title": "Water", "is_forum": True},
                },
            },
        }
        with mock.patch.dict(os.environ, {
            "TELEGRAM_CONTROL_JOB_ID": str(update_id), "TELEGRAM_MESSAGE_ID": "700", "TELEGRAM_CHAT_ID": str(chat_id),
        }):
            with mock.patch.object(
                on_message, "provision_bound_forum_starter",
                return_value={"created": True, "display_name": "Start Here"},
            ):
                on_message.handle_callback(update, update["callback_query"])

    def test_adding_the_bot_proposes_the_registered_folder_and_one_tap_binds_it(self):
        added = {"new_chat_members": [{"id": 9, "is_bot": True, "username": "ExampleBot"}]}
        self.assertTrue(on_message.bot_was_added(added))
        self.assertFalse(on_message.bot_was_added({"new_chat_members": [{"id": 8, "is_bot": False}]}))
        self.assertFalse(on_message.forum_is_authorized_or_prompt())

        prompt = self.outbox_texts()[-1]
        self.assertIn(f"Workspace: {self.folder}", prompt)
        self.assertIn("registered for this group with register-group", prompt)
        action = self.bind_action()
        self.assertEqual(json.loads(action["payload_json"])["registration"]["display_name"], "Water")

        with DurableStore(self.database_path) as store:
            self.assertIsNone(store.resolve_forum_workspace(-100777))
        self.tap(action["token"])
        with DurableStore(self.database_path) as store:
            self.assertEqual(store.resolve_forum_workspace(-100777).project_path, str(self.folder))
            self.assertEqual(store.forum_registrations()[0]["chat_id"], -100777)

    def test_authorize_tap_then_bare_bind_proposes_the_registered_folder(self):
        with DurableStore(self.database_path) as store:
            store.ensure_surface_binding(
                chat_id=-100777, message_thread_id=None, surface_type="control",
                display_name="Water", target_type="controller", target_id="control",
            )
        self.assertTrue(on_message.prompt_direct_forum_binding("/bind"))
        self.assertIn(f"Workspace: {self.folder}", self.outbox_texts()[-1])
        self.assertIsNotNone(self.bind_action())

    def prompt_in(self, chat_id, title, job):
        with mock.patch.dict(os.environ, {
            "TELEGRAM_CHAT_ID": str(chat_id), "TELEGRAM_CHAT_TITLE": title, "TELEGRAM_CONTROL_JOB_ID": job,
        }):
            self.assertFalse(on_message.forum_is_authorized_or_prompt())
        with DurableStore(self.database_path) as store:
            return store.connection.execute(
                "SELECT token FROM callback_actions WHERE action_type = 'authorize_bind_forum' AND chat_id = ?",
                (chat_id,),
            ).fetchone()["token"]

    def test_two_groups_with_the_registered_title_cannot_both_bind_it(self):
        first = self.prompt_in(-100777, "Water", "41")
        second = self.prompt_in(-100888, "Water", "42")
        self.tap(first, update_id=43)
        self.tap(second, update_id=44, chat_id=-100888)
        with DurableStore(self.database_path) as store:
            self.assertEqual(store.resolve_forum_workspace(-100777).project_path, str(self.folder))
            self.assertIsNone(store.resolve_forum_workspace(-100888))
            self.assertIsNone(store.resolve_surface_binding(-100888, None))
            self.assertEqual(store.forum_registrations()[0]["chat_id"], -100777)
        self.assertIn("already bound to another group", self.outbox_texts()[-2])
        # The second group was never authorized, so it is offered the generic setup card.
        self.assertIn("Authorize this private forum", self.outbox_texts()[-1])

    def test_a_registration_changed_after_the_prompt_is_refused_and_re_offered(self):
        token = self.prompt_in(-100777, "Water", "51")
        other = self.root / "elsewhere"
        other.mkdir()
        with DurableStore(self.database_path) as store:
            store.register_forum_project(display_name="Water", project_path=str(other), replace=True)
        self.tap(token, update_id=52)
        with DurableStore(self.database_path) as store:
            self.assertIsNone(store.resolve_forum_workspace(-100777))
        self.assertIn("changed since", self.outbox_texts()[-2])
        self.assertIn(f"Workspace: {other}", self.outbox_texts()[-1])

    def test_a_folder_that_left_the_discovery_roots_after_the_prompt_is_refused(self):
        token = self.prompt_in(-100777, "Water", "61")
        with mock.patch.object(on_message.discovery, "load_discovery_roots", return_value=[self.root / "elsewhere"]):
            self.tap(token, update_id=62)
        with DurableStore(self.database_path) as store:
            self.assertIsNone(store.resolve_forum_workspace(-100777))
            self.assertIsNone(store.forum_registrations()[0]["chat_id"])
        self.assertIn("changed since", self.outbox_texts()[-2])

    def test_bare_bind_offers_the_registered_folder_with_the_control_agent_enabled(self):
        with DurableStore(self.database_path) as store:
            store.ensure_surface_binding(
                chat_id=-100777, message_thread_id=None, surface_type="control",
                display_name="Water", target_type="controller", target_id="control",
            )
        with mock.patch.dict(os.environ, {
            "TELEGRAM_CONTROL_SETTINGS_JSON": json.dumps({"control_agent": {"enabled": True}}),
        }):
            self.assertTrue(on_message.control_agent_enabled())
            self.assertTrue(on_message.prompt_direct_forum_binding("/bind"))
            self.assertFalse(on_message.prompt_direct_forum_binding("the water project please"))
        self.assertIn(f"Workspace: {self.folder}", self.outbox_texts()[-1])

    def test_an_unregistered_group_keeps_the_typed_path(self):
        with mock.patch.dict(os.environ, {"TELEGRAM_CHAT_TITLE": "Somewhere Else", "TELEGRAM_CHAT_ID": "-100888"}):
            with DurableStore(self.database_path) as store:
                store.ensure_surface_binding(
                    chat_id=-100888, message_thread_id=None, surface_type="control",
                    display_name="Somewhere Else", target_type="controller", target_id="control",
                )
            self.assertTrue(on_message.prompt_direct_forum_binding("/bind"))
        self.assertIn("I need an exact existing folder path", self.outbox_texts()[-1])
        self.assertIsNone(self.bind_action())

    def test_a_folder_that_left_the_discovery_roots_is_not_offered(self):
        with mock.patch.object(on_message.discovery, "load_discovery_roots", return_value=[self.root / "elsewhere"]):
            self.assertIsNone(on_message.registered_forum_setup(chat_id=-100777, display_name="Water"))


class RegisterGroupCommandTests(unittest.TestCase):
    def test_register_then_list(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "life").mkdir()
            database = root / "controller.sqlite3"
            arguments = argparse.Namespace(
                db=database, list=False, name="Life", folder=str(root / "life"), provider=None, chat_id=None,
                replace=False,
            )
            with mock.patch.object(telegram_control.discovery, "load_discovery_roots", return_value=[root]):
                with redirect_stdout(StringIO()):
                    telegram_control.register_group_command(arguments)
                outside = argparse.Namespace(**{**vars(arguments), "folder": "/"})
                with self.assertRaises(StoreError):
                    telegram_control.register_group_command(outside)
            output = StringIO()
            with redirect_stdout(output):
                telegram_control.register_group_command(argparse.Namespace(db=database, list=True))
            self.assertEqual(json.loads(output.getvalue())[0]["project_path"], str(root / "life"))


    def test_re_pointing_needs_replace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "life").mkdir()
            (root / "other").mkdir()
            database = root / "controller.sqlite3"
            arguments = argparse.Namespace(
                db=database, list=False, name="Life", folder=str(root / "life"), provider=None, chat_id=None,
                replace=False,
            )
            with mock.patch.object(telegram_control.discovery, "load_discovery_roots", return_value=[root]):
                with redirect_stdout(StringIO()):
                    telegram_control.register_group_command(arguments)
                    moved = argparse.Namespace(**{**vars(arguments), "folder": str(root / "other")})
                    with self.assertRaises(StoreError):
                        telegram_control.register_group_command(moved)
                    telegram_control.register_group_command(argparse.Namespace(**{**vars(moved), "replace": True}))
                    with self.assertRaises(StoreError):
                        telegram_control.register_group_command(
                            argparse.Namespace(**{**vars(arguments), "name": "Li\u202efe"})
                        )
            with DurableStore(database) as store:
                self.assertEqual(
                    [r["project_path"] for r in store.forum_registrations()], [str(root / "other")]
                )

if __name__ == "__main__":
    unittest.main()
