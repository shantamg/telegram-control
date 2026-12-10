#!/usr/bin/python3
"""Mac receiver mode: a Mac-only Telegram bot that the Mac itself polls.

The Mac runs the ordinary receiver (`telegram_control.py run`: collector,
handler, store and outbox) with its own bot token, kept in the macOS Keychain
under its own service name. Telegram, not a bot machine, then vouches that a
reply, voice note or button answer came from the owner, so those can reach Mac
Herdr sessions again. This module holds only what differs from the shared
receiver:

* `update_refusal`: stricter than the shared owner check. A forwarded message,
  a message sent through an inline bot, on behalf of a chat, or by a bot is
  refused even when the owner's account carried it.
* `admit`: only Herdr topics reach the handler, plus the General-topic
  commands and buttons that authorize and bind a group. Anything else is
  stored as held and never run.
* `refuse_relay`: no bot machine's relay can reach this receiver, and it
  calls no relay: no hub, no peers. Every delivery into a session comes from
  this Mac's own Telegram poll.
* the `setup`, `launch-agent` and `check` commands for the owner on the Mac.

Mac bot mode is on when the private `config.json` says `"mac_bot": true`.
Without that key, or without the file, nothing here changes any behaviour. A
`config.json` that exists but cannot be read is an error, never "not a Mac bot".
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

import helper_paths


CONFIG_KEY = "mac_bot"
TOKEN_SERVICE_KEY = "token_keychain_service"
TOKEN_SERVICE = "telegram-control-mac-bot-token"
LAUNCH_AGENT_LABEL = "local.telegram-control-mac-bot"
LEGACY_LAUNCH_AGENT_LABEL = "local.telegram-bridge"
KEYCHAIN_SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
GENERAL_TOPIC = 1
RELAY_REFUSAL = (
    "This Mac runs its own Telegram bot: no Herdr relay reaches it, and it relays nothing to a bot machine."
)
# Telegram marks a message that the owner did not author in that chat.
FORWARD_FIELDS = (
    "forward_origin",
    "forward_from",
    "forward_from_chat",
    "forward_from_message_id",
    "forward_sender_name",
    "forward_signature",
    "forward_date",
)

APP_ROOT = Path(__file__).resolve().parent
TEMPLATE = APP_ROOT / "deploy" / f"{LAUNCH_AGENT_LABEL}.plist"


def deploy_root() -> Path:
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return data / "telegram-control"


def refusal(message: str) -> Exception:
    from durable_store import StoreError

    return StoreError(message)


def read_config(path: Optional[Path] = None) -> dict[str, Any]:
    """The private config. Only a file that does not exist reads as empty.

    A Mac bot cannot exist without this file (`setup` writes it and the
    receiver needs its pairing), so an absent file means "not a Mac bot". A
    file that is there but cannot be read, parsed, or is not a JSON object is
    an error: reading it as empty would turn the Mac bot's guards off.
    """
    path = path or helper_paths.CONFIG_PATH
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if path.is_symlink():
            raise refusal(f"{path} is a link to a file that does not exist, so this host cannot tell whether "
                          "it is a Mac bot. Nothing is relayed until the file is fixed.") from None
        return {}
    except (OSError, ValueError) as exc:
        raise refusal(f"Could not read {path} ({type(exc).__name__}), so this host cannot tell whether "
                      "it is a Mac bot. Nothing is relayed until the file is readable.") from None
    try:
        value = json.loads(text)
    except ValueError:
        raise refusal(f"{path} is not valid JSON, so this host cannot tell whether it is a Mac bot. "
                      "Nothing is relayed until the file is fixed.") from None
    if not isinstance(value, dict):
        raise refusal(f"{path} must hold a JSON object, so this host cannot tell whether it is a Mac bot. "
                      "Nothing is relayed until the file is fixed.")
    return value


def enabled(config: Optional[dict[str, Any]] = None) -> bool:
    """Whether this host's receiver is a Mac bot."""
    config = read_config() if config is None else config
    if CONFIG_KEY not in config:
        return False
    value = config[CONFIG_KEY]
    if not isinstance(value, bool):
        raise refusal(f'"{CONFIG_KEY}" in {helper_paths.CONFIG_PATH} must be true or false, not {value!r}.')
    return value


def token_service(default: str) -> str:
    """The Keychain service holding this host's bot token.

    A Mac bot keeps its token apart from the legacy `telegram-bridge-bot-token`
    item, so an older token that another receiver now polls is never used.
    """
    config = read_config()
    if TOKEN_SERVICE_KEY not in config:
        if enabled(config):
            raise refusal(f'{helper_paths.CONFIG_PATH} says this is a Mac bot but has no "{TOKEN_SERVICE_KEY}". '
                          "Run `mac_bot.py setup` again; the earlier receiver's token is never used instead.")
        return default
    service = config[TOKEN_SERVICE_KEY]
    if isinstance(service, str) and KEYCHAIN_SERVICE.fullmatch(service):
        return service
    raise refusal(f'"{TOKEN_SERVICE_KEY}" in {helper_paths.CONFIG_PATH} is not a Keychain service name. '
                  "The earlier receiver's token is never used instead.")


def update_refusal(update: dict[str, Any]) -> Optional[str]:
    """Why a Mac bot refuses an update the shared owner check let through."""
    callback_query = update.get("callback_query")
    if isinstance(callback_query, dict):
        sender = callback_query.get("from") or {}
        return "bot_sender" if sender.get("is_bot") is not False else None
    message = update.get("message")
    if not isinstance(message, dict):
        return "chat"
    if message.get("is_automatic_forward") or any(field in message for field in FORWARD_FIELDS):
        return "forwarded"
    if "via_bot" in message:
        return "via_bot"
    if "sender_chat" in message:
        return "sender_chat"
    sender = message.get("from") or {}
    if sender.get("is_bot") is not False:
        return "bot_sender"
    return None


def admit(update: dict[str, Any], *, targets_herdr: bool) -> bool:
    """Whether an authorized update may reach the handler on a Mac bot.

    Herdr topics are the Mac bot's purpose. In the General topic, commands
    (`/bind`, `/help`) and button taps authorize and bind a group. Everything
    else, including the private chat and other topics, is held unrun: nothing
    starts an agent on this Mac from Telegram except a linked session's topic.
    """
    if targets_herdr:
        return True
    if isinstance(update.get("callback_query"), dict):
        # Callback tokens are owner-bound and checked by the handler.
        return True
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    if chat.get("type") != "supergroup" or chat.get("is_forum") is not True:
        return False
    thread = message.get("message_thread_id")
    in_general = thread is None or thread == GENERAL_TOPIC
    return in_general and str(message.get("text") or "").startswith("/")


def refuse_relay() -> None:
    """Raise when this host is a Mac bot: relays neither reach it nor leave it."""
    if enabled():
        from durable_store import StoreError

        raise StoreError(RELAY_REFUSAL)


# --- Owner commands on the Mac -------------------------------------------------


def launch_agent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"


def stable_app() -> Path:
    """The self-updating release link, so a new release is picked up on restart."""
    return deploy_root() / "app"


def render_launch_agent(*, python: str = "/usr/bin/python3", app: Optional[Path] = None,
                        home: Optional[Path] = None) -> dict[str, Any]:
    app = app or stable_app()
    home = home or Path.home()
    text = TEMPLATE.read_text(encoding="utf-8")
    for placeholder, value in (
        ("{{PYTHON}}", python),
        ("{{APP}}", str(app)),
        ("{{DATABASE}}", str(helper_paths.CONFIG_DIR / "controller.sqlite3")),
        ("{{HOME}}", str(home)),
    ):
        text = text.replace(placeholder, value)
    if "{{" in text:
        raise ValueError("The launch agent template has an unfilled placeholder.")
    return plistlib.loads(text.encode("utf-8"))


def setup_problems() -> list[str]:
    """What stops this Mac from becoming a Mac bot without losing older state."""
    problems = []
    earlier = helper_paths.CONFIG_PATH.exists() or (helper_paths.CONFIG_DIR / "controller.sqlite3").exists()
    if earlier and not enabled():
        problems.append(
            f"{helper_paths.CONFIG_DIR} belongs to an earlier Telegram Control install. "
            "Move it aside first (docs/guides/mac-bot.md, step 2)."
        )
    legacy = Path.home() / "Library" / "LaunchAgents" / f"{LEGACY_LAUNCH_AGENT_LABEL}.plist"
    if legacy.exists():
        problems.append(
            f"The earlier receiver's launch agent {legacy} is installed. "
            "Unload it and move it aside first (docs/guides/mac-bot.md, step 2)."
        )
    return problems


def setup_command(_: argparse.Namespace) -> int:
    import telegram_bridge as bridge

    if sys.platform != "darwin":
        raise bridge.BridgeError("The Mac bot runs on macOS only.")
    problems = setup_problems()
    if problems:
        raise bridge.BridgeError(" ".join(problems))
    # The token service is recorded before pairing, so the shared setup stores
    # the new token under the Mac bot's own Keychain item.
    preserved = read_config()
    bridge.save_config({**preserved, CONFIG_KEY: True, TOKEN_SERVICE_KEY: TOKEN_SERVICE})
    bridge.setup_command(argparse.Namespace())
    config = bridge.load_config()
    config.update({
        CONFIG_KEY: True,
        TOKEN_SERVICE_KEY: TOKEN_SERVICE,
        # Through the stable release link, so each turn runs the installed release.
        "handler_path": str(stable_app() / "on_message.py"),
    })
    bridge.save_config(config)
    print()
    print("The Mac bot is paired. Next: python3 mac_bot.py launch-agent, then the steps in docs/guides/mac-bot.md.")
    return 0


def launch_agent_command(args: argparse.Namespace) -> int:
    import telegram_bridge as bridge

    if not enabled():
        raise bridge.BridgeError("Run `mac_bot.py setup` first: this host is not a Mac bot.")
    plist = render_launch_agent()
    if args.print:
        sys.stdout.write(plistlib.dumps(plist).decode("utf-8"))
        return 0
    path = launch_agent_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    (Path.home() / "Library" / "Logs").mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(plistlib.dumps(plist))
    temporary.chmod(0o600)
    temporary.replace(path)
    print(f"Wrote {path}. Start it with: launchctl bootstrap gui/{os.getuid()} {path}")
    return 0


def check_report() -> dict[str, Any]:
    """A secret-free summary of this host's Mac bot state."""
    import herdr_telegram
    import telegram_bridge as bridge

    config = read_config()
    report: dict[str, Any] = {
        "mac_bot": enabled(config),
        "paired": bool(config.get("owner_user_id") and config.get("chat_id")),
        "bot_username": config.get("bot_username"),
        "token_service": token_service(bridge.KEYCHAIN_TOKEN_SERVICE),
        "control_agent": bool(
            ((config.get("telegram_control") or {}).get("control_agent") or {}).get("enabled")
        ),
        "launch_agent": launch_agent_path().is_file(),
        "database": (helper_paths.CONFIG_DIR / "controller.sqlite3").is_file(),
        "hub_relay_entry": (deploy_root() / "mac-relay-entry.py").is_file(),
        "relay_config_hub": bool(herdr_telegram.relay_configuration().get("hub")),
        "problems": [],
    }
    if not report["mac_bot"]:
        report["problems"].append("Not a Mac bot: run `mac_bot.py setup`.")
    if report["mac_bot"] and not report["paired"]:
        report["problems"].append("Not paired: run `mac_bot.py setup` again.")
    if report["token_service"] != TOKEN_SERVICE:
        report["problems"].append("The token is not in the Mac bot's own Keychain item.")
    if report["control_agent"]:
        report["problems"].append("The Control agent is on; the Mac bot runs Herdr topics only.")
    legacy = Path.home() / "Library" / "LaunchAgents" / f"{LEGACY_LAUNCH_AGENT_LABEL}.plist"
    if legacy.exists():
        report["problems"].append(f"The earlier receiver's launch agent is installed: {legacy}.")
    if report["mac_bot"] and report["paired"]:
        try:
            bot = bridge.api_call(bridge.read_token(), "getMe")
            report["token_bot"] = bot.get("username")
            if bot.get("username") != config.get("bot_username"):
                report["problems"].append("The Keychain token belongs to a different bot than the pairing.")
        except bridge.BridgeError as exc:
            report["problems"].append(f"Token check failed: {exc}")
    if sys.platform == "darwin":
        result = subprocess.run(
            ["/bin/launchctl", "print", f"gui/{os.getuid()}/{LAUNCH_AGENT_LABEL}"],
            capture_output=True, text=True, check=False,
        )
        report["running"] = result.returncode == 0 and "state = running" in result.stdout
    report["posts_go_to"] = (
        "hub (mac-relay-entry.py is in place)" if report["hub_relay_entry"] else "this Mac bot"
    )
    report["ok"] = not report["problems"]
    return report


def check_command(_: argparse.Namespace) -> int:
    report = check_report()
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("setup", help="Store the Mac bot's token in Keychain and pair the owner.")
    launch = commands.add_parser("launch-agent", help="Write the Mac bot's LaunchAgent from deploy/.")
    launch.add_argument("--print", action="store_true", help="Print the plist instead of writing it.")
    commands.add_parser("check", help="Report the Mac bot's state without secrets.")
    args = parser.parse_args(argv)
    import telegram_bridge as bridge
    from durable_store import StoreError

    handlers = {"setup": setup_command, "launch-agent": launch_agent_command, "check": check_command}
    try:
        return handlers[args.command](args)
    except (bridge.BridgeError, StoreError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
