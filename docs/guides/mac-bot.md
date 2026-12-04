# A Mac-only Telegram bot for Mac Herdr sessions

The Mac runs its own Telegram receiver with its own bot. The Mac polls
Telegram itself, so a reply, a voice note or a button answer in one of its
topics reaches a Mac Herdr session only when Telegram says it came from the
owner's account. No bot machine relays anything into the Mac.

This mode is called **Mac bot**. It is the ordinary receiver
(`telegram_control.py run`, with the same handler, store and outbox) and adds
four rules, in `mac_bot.py`:

- **The token stays on the Mac.** It is kept in the macOS Keychain under its
  own item, `telegram-control-mac-bot-token`. The code already supports a
  Keychain token on macOS and a `0600` file on Linux. The Mac bot uses the
  Keychain. It never reads the older `telegram-bridge-bot-token` item, so a
  token that another receiver polls today is never picked up by mistake.
- **Only the owner's own messages are delivered.** Each update must come from
  the paired Telegram user id, as for every receiver. A Mac bot also refuses
  forwarded messages, messages sent through an inline bot or on behalf of a
  chat, and anything sent by a bot. A refused update is stored as its id and
  the reason only.
- **Only Herdr topics reach the handler.** Text, voice notes and button
  answers in a linked Herdr topic are delivered into that session. In a
  group's General topic, commands such as `/bind` and button taps work, so a
  group can be authorized and bound. Everything else, including the private
  chat and other topics, is stored as held and never run. The log calls
  these `update_held_for_mac`. The Control agent stays off.
- **No relay, in either direction.** The relay entry point
  (`herdr_telegram.py relay`) refuses every request on a Mac bot, and the Mac
  bot calls no hub and no peer. `herdr-telegram` in a Mac session posts
  through this Mac's own store, even if `herdr-relay.json` still names a
  hub.

The receiver only connects outward. It long-polls `api.telegram.org` over
HTTPS and listens on nothing.

## What you need

- The Mac's Herdr install: Telegram Control under
  `~/.local/share/telegram-control/app` and the `herdr-telegram` launcher.
  Herdr hosts already have both.
- `/usr/bin/python3`, which is Python 3.9 or newer.
- For voice notes: ffmpeg (`brew install ffmpeg`) and the Handy app with its
  Parakeet model, as for a local Mac install
  ([local Mac setup](../getting-started/local-mac.md)). Text and buttons work
  without them.
- One or more private Telegram groups with topics turned on, for Mac
  sessions. You create them. The hub's groups can't be used, because a group
  belongs to one bot's receiver.

All commands below run on the Mac, in Terminal, from
`~/.local/share/telegram-control/app`.

## 1. Create the bot with BotFather

1. Open [@BotFather](https://t.me/BotFather) and send `/newbot`.
2. Give it a name and a username, for example `yourname_mac_bot`.
3. Keep the token BotFather shows open for step 3. Don't paste it into a file
   or a chat.

It must be a **new** bot. The hub's bot already has one receiver, and
Telegram allows only one poller per token.

## 2. Check for an earlier install on this Mac

The Mac bot keeps its state in `~/Library/Application Support/telegram-bridge/`,
where Herdr sessions' `herdr-telegram` finds it. An older local
Telegram Control install used the same folder. Setup refuses to run over it.
Check first:

```sh
launchctl list | grep -i telegram
ls ~/Library/LaunchAgents/ | grep -i telegram
ls ~/Library/Application\ Support/telegram-bridge/
```

If an older receiver is listed (`local.telegram-bridge`), stop it and move its
files aside. Nothing is deleted:

```sh
launchctl bootout gui/$(id -u)/local.telegram-bridge
mv ~/Library/LaunchAgents/local.telegram-bridge.plist ~/Library/LaunchAgents/local.telegram-bridge.plist.before-mac-bot
mv ~/Library/Application\ Support/telegram-bridge ~/Library/Application\ Support/telegram-bridge.before-mac-bot
```

If the folder holds only `herdr-relay.json`, leave it where it is. Setup
doesn't need it moved, and a Mac bot ignores its `hub` setting.

## 3. Pair

```sh
python3 mac_bot.py setup
```

It asks for the token with hidden input, checks it with Telegram, and saves
it in the Keychain item `telegram-control-mac-bot-token`. Then it asks you to
send `pair` to the new bot from your own Telegram account, and records your
user id and private chat. This is the shared pairing. Only that account is
accepted from then on.

## 4. Install and start

```sh
python3 mac_bot.py launch-agent
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.telegram-control-mac-bot.plist
```

The first command writes the LaunchAgent from
`deploy/local.telegram-control-mac-bot.plist`. It runs
`telegram_control.py run` through the stable `app` link, so a self-update
reaches it at its next restart. When the self-updater installs a new release,
it queues `request-restart`, and the receiver restarts once no turn is in
flight. Logs go to `~/Library/Logs/telegram-control-mac-bot.log` and
`telegram-control-mac-bot.error.log`.

## 5. Add your groups

For each private group you made for Mac sessions:

1. In the group's settings, add the bot as an administrator with
   **Manage topics** (and **Delete messages**, for topic teardown).
2. In the group's General topic, send `/bind ` followed by the folder its
   sessions work in, for example `/bind /Users/you/desks/life`. Tap the
   buttons it shows to authorize the group and confirm the folder. If it
   creates a "Start Here" topic, ignore it: on a Mac bot, messages there are
   held and nothing runs.

A session links into the group whose folder contains its working directory,
or into the group named with `--group`.

## 6. Check

```sh
python3 mac_bot.py check
```

It prints JSON with no secrets: whether this is a Mac bot, whether it is
paired, the Keychain item in use, whether the token belongs to the paired bot,
whether the LaunchAgent is running, and where Mac posts go. `"ok": true` means
no problem was found. Then try it from a Mac Herdr session:

1. Ask the agent to run `herdr-telegram link --name "Mac test"`. It answers
   with the topic link.
2. In that topic, type a short request. The topic shows "Received", then
   "Delivered", and the agent answers in the topic.
3. Send a voice note. The topic shows what you said, and the agent answers.
4. Ask the agent to run `herdr-telegram ask --key test --option Yes --option No`
   with a question on stdin. Tap a button, and the answer arrives in the
   session.

## Coexisting with the hq-bot hub during the fresh-start cutover

Until you switch, Mac sessions keep posting to the hub. The Mac's
`herdr-telegram` launcher runs `~/.local/share/telegram-control/mac-relay-entry.py`
whenever that file exists, and that script posts to the hub. Those topics stay
posts only, as before, and nothing from the hub is typed into a Mac session.

- **Before the switch:** the Mac bot runs and its groups are bound, but no
  session uses it yet. To try it from one session, run the app's script
  directly:
  `python3 ~/.local/share/telegram-control/app/herdr_telegram.py link --name "Mac test"`.
  It uses the Mac bot, because a Mac bot never calls a hub.
- **Switch Mac posts to the Mac bot:**
  `mv ~/.local/share/telegram-control/mac-relay-entry.py ~/.local/share/telegram-control/mac-relay-entry.py.before-mac-bot`.
  From then on, every Mac session's `herdr-telegram` uses the Mac bot.
  `mac_bot.py check` then reports `"posts_go_to": "this Mac bot"`.
- **After the switch:** the old Mac topics on the hub stay where they are. A
  session that had one links a new topic on the Mac bot. The hub's `mac` peer
  entry can be removed, or left in place, because nothing calls it. Old Mac
  topics on the hub close by age, through the hub's `prune`.
- The hub's fresh start (receiver on hq-bot, peers pull) doesn't change any
  of this. The Mac is not one of its peers for replies, and it doesn't need
  to be one for posts once you switch.

## Rollback

1. Move the hub launcher back:
   `mv ~/.local/share/telegram-control/mac-relay-entry.py.before-mac-bot ~/.local/share/telegram-control/mac-relay-entry.py`.
   Mac sessions post to the hub again.
2. Stop the Mac bot:
   `launchctl bootout gui/$(id -u)/local.telegram-control-mac-bot`, then move
   `~/Library/LaunchAgents/local.telegram-control-mac-bot.plist` aside.
3. To retire it completely, delete the bot with BotFather (`/deletebot`) and
   its Keychain item:
   `security delete-generic-password -s telegram-control-mac-bot-token`.
   Then move `~/Library/Application Support/telegram-bridge` aside. If you
   moved an older install aside in step 2, move it back.

The Mac bot's store keeps its topics and history until you remove the folder.
