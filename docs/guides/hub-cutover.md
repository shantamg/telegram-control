# Move the Telegram hub to hq-bot in one cutover

This runbook moves the single Telegram Control receiver (the hub: it holds the
bot token and polls Telegram) from lovely-bot to hq-bot, and starts the topics
fresh. It is one cutover, not a staged migration. Owner decisions,
2026-12-04: roll everything out at once and start fresh; old topics are
**deleted** (option B), and "I do want to keep the icons that we've set up."

- **Icons first.** Before anything is deleted, every topic's icon
  (`icon_custom_emoji_id`, `icon_color`) is written to `topic-icons.json`
  with what the topic was: its group, the space that group maps to, and for
  a desk lead topic its machine and desk. New lead topics and topics with the
  same name in the same group get those icons back. Group photos are not
  touched.
- **Every topic the old hub knows is deleted in one explicit step**
  (`herdr-telegram retire-topics --delete`), after a dry run that lists each
  one with its icon. Deletion removes the history and cannot be undone. It is
  its own command: no install, update or other command runs it.
- The old store is **archived, not migrated**. No binding, lead record or
  queued message moves to hq-bot.
- After the switch, every desk lead links its lead topic again, and any other
  session that wants a topic links one.
- **The Mac stays posts-only.** Nothing connects into the Mac. Its outbound
  peer alias is pointed at hq-bot instead of lovely-bot, and it keeps exactly
  the actions it has today (link, text, voice, photo, unlink). Mac replies are
  an open question for the owner (ask `tc-mac-replies`) and are not part of
  this cutover.

hq-bot accepts no inbound connections, so mmc-bot and lovely-bot become
**pull peers**: they spool their requests and the hub collects them over the
receiver-to-peer SSH key that already exists
([linux-herdr: pull](../getting-started/linux-herdr.md#a-peer-that-cannot-reach-the-receiver-pull)).

## Who does what

| Who | Does |
| --- | --- |
| **Owner** | Approves the window. Moves the bot token to hq-bot (pairing on hq-bot over hidden input). Binds the groups in Telegram. Updates the Mac. Says go or roll back |
| **HQ** (hq-bot, with the owner's OK) | Everything on mmc-bot and lovely-bot (through `hc`), and the receiver install on hq-bot |
| **Tooling desk** | Nothing on any host. It wrote this runbook and the code, and answers questions |

No step below is run by a desk worker. Steps on another machine are HQ's (or
the owner's on the Mac).

## Before the window

1. **Code.** The pull relay with topic retirement and alert-owner
   (`tooling/telegram-hub-pull`, which includes #50), unlink and prune
   (`tooling/telegram-unlink`), space groups (`tooling/telegram-space-groups`),
   desk groups (`tooling/telegram-desk-groups`),
   and lead topics (`tooling/telegram-lead-topics`, `-lead-explicit`) are merged
   into `main`. Every host runs that release:
   `python3 ~/.local/share/telegram-control/app/deploy/herdr-host.py check --compare-branch main`
   exits 0 on hq-bot, mmc-bot, lovely-bot and the Mac.
2. **Relay path (4).** The tailnet relay aliases from in-flight item (4) are in
   place; the aliases below are whatever (4) settled on.
3. **Keys on hq-bot (HQ).** hq-bot gets the restricted receiver-to-peer key and
   SSH alias for each bot peer: `IdentitiesOnly yes`,
   `StrictHostKeyChecking yes`, pinned host keys. On each bot peer the key's
   `authorized_keys` line is the forced command
   `restrict,command="/usr/bin/python3 /absolute/path/herdr_telegram.py relay"`.
   This is the same key shape lovely-bot uses today; it adds no reach that
   hq-bot's `hc` links do not already have.
4. **The Mac's key (HQ, owner OK).** hq-bot's `authorized_keys` gets the Mac's
   outbound relay key with `command="… herdr_telegram.py relay --peer mac"`,
   exactly as on lovely-bot today.
5. **hq-bot's peer config (HQ).** Write hq-bot's
   `~/.config/telegram-bridge/herdr-relay.json` (not yet live: no receiver runs
   there):

   ```json
   {
     "desk_groups": {
       "hq-bot:/home/ubuntu/desks/hq":                     "HQ",
       "hq-bot:/home/ubuntu/desks/tooling":                "Telegram Control",
       "lovely-bot:/home/ubuntu/desks/lovely/lovely":      "Lovely",
       "lovely-bot:/home/ubuntu/desks/lovely/metrics-lab": "Lovely",
       "mmc-bot:/home/ubuntu/desks/akasha/scheduler4":     "Scheduler 4",
       "mmc-bot:/home/ubuntu/desks/mmc/reservations":      "Reservations",
       "mmc-bot:/home/ubuntu/desks/mmc/water":             "Water"
     },
     "spaces": {"Tooling": "Telegram Control", "Akasha": "Scheduler 4",
                "Lovely": "Lovely", "Life": "Life", "MMC": "Reservations"},
     "peers": {
       "mmc-bot":    {"ssh": "<hq-to-mmc relay alias>",    "script": "<path>/herdr_telegram.py", "group": "Reservations", "pull": true},
       "lovely-bot": {"ssh": "<hq-to-lovely relay alias>", "script": "<path>/herdr_telegram.py", "group": "Lovely",       "pull": true},
       "mac":        {"outbound_only": true, "group": "Lovely", "groups": ["Telegram Control", "Life"]}
     }
   }
   ```

   lovely-bot was the receiver, so it has no peer key toward a hub yet: it
   becomes a peer here like mmc-bot. slam-bot is left out unless it is
   reachable from hq-bot.

   `desk_groups` gives each desk its own group (owner decisions
   `tc-water-group`, one group per MMC project, and `tc-hq-group`, HQ gets
   its own). It is checked first for a desk's lead topic and for any session
   whose terminal carries that desk's `desk` label; a session with no desk
   label, or a desk not in the map, still goes by `spaces`. A key is
   `<machine>:<desk folder>` (the machine is the peer's key above, or
   `hq-bot` for hq-bot's own sessions) or a bare desk folder for any machine;
   a value is the group's name as bound, or its chat id. The desks above are
   every `DESK.md` under `~/desks` on hq-bot, lovely-bot and mmc-bot on
   2026-12-04; MMC has two project desks, Reservations and Water, and each
   new MMC project desk adds one line and one group. `metrics-lab` could be
   left out (its space already maps to Lovely); it is listed so the map says
   where every desk goes. A desk whose group is not bound yet falls back to
   its space's group, and the link's reply says so in `group_note`. A bad
   entry (a relative path, a non-string name) is skipped and reported, never
   fatal. Mac sessions are outbound-only and carry no desk label the hub can
   check, so they keep `spaces` and the Mac's `groups`.

### Dry run (no Telegram, nothing live)

Run these before the window. Each only reads, or runs in a temp folder.

1. **The delete list and the icon record (HQ, on lovely-bot).**
   `herdr-telegram retire-topics --dry-run --machine lovely-bot > ~/retire-dry-run.json`
   writes `~/.config/telegram-bridge/topic-icons.json` and prints
   `would_delete`: every topic with group, name, kind (`lead`, `herdr`,
   `other`), machine, desk, space, `icon_custom_emoji_id`, `icon_color` and
   `icon_known`. Nothing is queued. The owner reads the list. A topic whose
   icon the receiver never saw (`icon_known: false`) is one the owner may
   want to note by hand; Telegram offers no call that reads an icon, so the
   record comes from the service messages the receiver stored.
2. **Watch reachability (HQ, on hq-bot), per bot peer:**

   ```sh
   printf '{"action":"watch"}\n' | ssh <hq-to-peer relay alias> telegram-control
   ```

   It prints `{"watch": "ready", "protocol": 1, …}` and returns as stdin
   closes. An error naming `'address'` means the peer still runs code without
   `watch`; update it first.
3. **The pull path end to end, locally (HQ or Tooling, on hq-bot, in a temp
   HOME, under `gate run`).** `python3 -m unittest tests.test_relay_pull -v`
   runs real peer relay processes on a temp spool against the poller:
   requests are answered in order, a dropped session resumes without loss or
   duplicates, a request whose caller crashed is answered once, an older peer
   is recognised, and a pull peer with no hub returns `queued` and exit 0.

## The cutover, in order

Tell the owner not to type in any topic from step 1 until step 8.
Every step is a separate, explicit action; none of them runs from an install.

1. **Record icons, then delete every old topic (HQ, owner's explicit OK, on
   lovely-bot).** Run the dry run again so the record is current
   (`retire-topics --dry-run --machine lovely-bot`), keep a copy of
   `topic-icons.json` outside the config folder, then
   `herdr-telegram retire-topics --delete > ~/retire-deleted.json`. It refuses
   if the record is missing or a topic appeared since the dry run. Every
   binding on those topics is revoked and one `deleteForumTopic` is queued per
   topic; lovely-bot's running sender sends them.
2. **Drain, then stop lovely-bot's receiver (HQ).** Wait until
   `python3 ~/.local/share/telegram-control/app/telegram_control.py status`
   shows the outbox empty (every `deleteForumTopic` has gone out) and no
   leased inbox, router, agent or outbox work. Then
   `systemctl --user disable --now telegram-control.service`. This is the one
   intended direct stop: the receiver is being retired, and nothing is in
   flight once drained.
3. **Archive lovely-bot's store (HQ).** Move, do not delete:
   `mv ~/.config/telegram-bridge ~/.config/telegram-bridge.before-hq-$(date +%F)`.
   Copy `topic-icons.json` from the archive to hq-bot's
   `~/.config/telegram-bridge/topic-icons.json` (HQ, through `hc`).
   Then recreate `~/.config/telegram-bridge/` holding only the peer config of
   step 5. The archive keeps the token copy, store and old relay config for
   rollback; remove the token from it only after the cutover is confirmed.
4. **Install the receiver on hq-bot.** HQ installs the release and its
   service files ([linux-herdr](../getting-started/linux-herdr.md)); the
   **owner** pairs the bot token on hq-bot with
   `python3 telegram_bridge.py setup` (hidden input). Check the speech runtime
   came along: `python3 ~/.local/share/telegram-control/app/deploy/herdr-host.py check`
   exits 5 and names the missing piece if hq-bot cannot transcribe voice notes. The token moves; no one
   else handles it. Then `systemctl --user enable --now telegram-control.service`
   and, with hq-bot's `herdr-relay.json` from "Before the window",
   `systemctl --user enable --now telegram-relay-poll.service` (copied from
   `deploy/`). hq-bot starts with a fresh store: no topics, no bindings, and
   the icon record in its config folder.
5. **Peers switch to pull (HQ).** On mmc-bot and lovely-bot, keep a copy and
   write the pull config:

   ```sh
   cp ~/.config/telegram-bridge/herdr-relay.json ~/.config/telegram-bridge/herdr-relay.json.before-hq   # mmc-bot
   echo '{"hub_mode": "pull"}' > ~/.config/telegram-bridge/herdr-relay.json
   ```

   (lovely-bot's old file is already in the step 3 archive.) From this moment
   their `herdr-telegram` commands spool, and hq-bot's poller collects them.
6. **The Mac points at hq-bot (owner, on the Mac).** The Mac's outbound relay
   alias (`mac-relay-entry.py`'s hub) targets hq-bot instead of lovely-bot.
   Nothing else on the Mac changes: it stays posts-only.
7. **Bind the groups (owner, in Telegram).** hq-bot's store is new, so each
   group is authorized and bound again on the new receiver
   ([telegram-group](../getting-started/telegram-group.md)): HQ, Telegram
   Control, Scheduler 4, Reservations, Water, Lovely and Life, each `/bind` to
   a folder on hq-bot. HQ and Water are new groups the owner creates first,
   private forum groups with the bot as admin. The bot is already an admin in them. A group no longer needed can
   be removed with `/removegroup`.
8. **Check, then re-link (HQ, then each lead).**
   - On hq-bot: `telegram_control.py status` is healthy;
     `journalctl --user -u telegram-relay-poll -n 20` shows no `watch failed`
     for either peer.
   - On hq-bot: `herdr-telegram check-groups` prints every `desk_groups` and
     `spaces` entry with the bound group it resolves to, and exits 0 with an
     empty `problems` list. Any problem names the entry (a group not bound
     yet, or a bad entry); links for it fall back until it is fixed. It
     changes nothing and can be run again after each `/bind`.
   - One link and one reply per host: a session on hq-bot, on mmc-bot and on
     lovely-bot each runs `herdr-telegram link --name "cutover check"`, gets a
     URL within 30 s (not `queued`), the owner replies in each topic, and the
     reply reaches the session. From the Mac, one `link` and one `text` arrive
     in a "· mac, posts only" topic.
   - Every desk lead runs `herdr-telegram link --lead` (or `desk` does it at
     its next lead start); its topic opens with the icon recorded for its
     desk. Any other session links when it next wants a topic; one with the
     same name in the same group gets its old icon. If Telegram refuses an
     icon (a bot may only use Telegram's forum-topic icon set), the topic
     opens without it and the owner can set it by hand.
   - Close the check topics with `herdr-telegram unlink`.

## Rollback to lovely-bot

Possible at any step, and after the cutover until the archive is cleared.

1. On hq-bot (HQ): `systemctl --user disable --now telegram-relay-poll.service
   telegram-control.service`. One receiver per token: hq-bot must stop polling
   before lovely-bot starts.
2. On lovely-bot (HQ): move the current `~/.config/telegram-bridge` aside and
   move `~/.config/telegram-bridge.before-hq-<date>` back. On mmc-bot, restore
   `herdr-relay.json.before-hq`. On the Mac (owner), point the alias back at
   lovely-bot.
3. `systemctl --user enable --now telegram-control.service` on lovely-bot.
4. The deleted topics do not come back: deletion is final in Telegram.
   Sessions on lovely-bot link again; with `topic-icons.json` in lovely-bot's
   restored config folder, they get the recorded icons too. Rolling back
   before step 1 loses nothing.
5. Requests a pull peer spooled while hq-bot was the hub and that were never
   answered stay in `~/.config/telegram-bridge/relay-spool/` on that peer; with
   push restored nothing reads them, and they expire after a day. Delete the
   folder if they should not linger.

## Mixed versions during and after the cutover

| Situation | What happens |
| --- | --- |
| Peer on pull, hub has no poller yet (or older code) | Each command waits 30 s, prints `{"queued": true}` and exits 0. The request waits in the spool, up to a day, for the poller |
| Hub poller, peer still on code without `watch` | The older relay waits for EOF; the poller closes stdin after 20 s, sees the old refusal, logs "its relay has no watch yet" and retries every 10 minutes. The peer must be updated before step 5 |
| A peer without `hub_mode` | Unchanged push to `hub`. The poller only watches peers marked `"pull": true` |
| Hub on code without `desk_groups` | The key is ignored: every link goes by `spaces`, as before |
| Peer on code without desk labels in `inspect` | The hub sees no desk, so `desk_groups` does not apply to that peer's sessions; they go by `spaces` |
| Dropped SSH session mid-request | The peer streams every unanswered request again on the next session; the hub answers a repeat from its `herdr-pull:<peer>:<id>` record instead of running it twice |
| A peer's relay asked for something other than `inspect`, `deliver`, `desk`, `watch`, `answer` | Refused before anything is read ("supports only …"). Inside a `watch` session only `answer` lines are accepted |
| Older hub, new Mac or peer posting through push | Unchanged |
| `alert-owner` from unattended jobs | Merged into this branch. On a pull peer the alert is spooled and collected like any other request; if the hub has not answered in 30 s the job prints `queued for the hub` and exits 0, and the event id keeps it to one message when the hub collects it |
| Old hub sending the deletes | `deleteForumTopic` is a plain outbox call the running sender already handles; a topic already gone counts as deleted |
| Poller and controller | Separate units. Installing, restarting or stopping `telegram-relay-poll.service` never touches the controller or turns in flight. No schema change; the poller's records are ordinary `controller_state` rows that older code ignores |
