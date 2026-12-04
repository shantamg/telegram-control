# Move the Telegram hub to hq-bot in one cutover

This runbook moves the single Telegram Control receiver (the hub: it holds the
bot token and polls Telegram) from lovely-bot to hq-bot, and starts the topics
fresh. It is one cutover, not a staged migration. Owner decision, 2026-12-04:
roll everything out at once; every existing Telegram topic is closed, and
every session links again in the new system.

- Every Herdr topic on the old hub is **closed in one pass**, not deleted:
  history stays, and Telegram's `reopenForumTopic` (or the topic menu's
  "Reopen topic") undoes it.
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

1. **Code.** The pull relay (`tooling/telegram-hub-pull`), unlink and prune
   (`tooling/telegram-unlink`), space groups (`tooling/telegram-space-groups`),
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

### Dry run (no Telegram, nothing live)

Run these before the window. Each only reads, or runs in a temp folder.

1. **The old hub's close list (HQ, on lovely-bot).**
   `herdr-telegram prune --all --dry-run` prints every active Herdr topic as
   `would_revoke`, with names. Nothing is queued. Keep the output: it is the
   rollback list.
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

1. **Close every old topic in one pass (HQ, owner OK, on lovely-bot).**
   `herdr-telegram prune --all > ~/telegram-cutover-closed.json`. Every active
   Herdr binding is revoked, and each topic gets one line ("Telegram Control
   moved to a new hub; this topic is closed and its history kept. Ask the
   session to link again for a new topic.") and is closed. Nothing is deleted.
   Topics that are not Herdr topics (if the dry run's store had any) are left;
   the owner closes them by hand in Telegram.
2. **Drain, then stop lovely-bot's receiver (HQ).** Wait until
   `python3 ~/.local/share/telegram-control/app/telegram_control.py status`
   shows the outbox empty (the closing lines and closes have gone out) and no
   leased inbox, router, agent or outbox work. Then
   `systemctl --user disable --now telegram-control.service`. This is the one
   intended direct stop: the receiver is being retired, and nothing is in
   flight once drained.
3. **Archive lovely-bot's store (HQ).** Move, do not delete:
   `mv ~/.config/telegram-bridge ~/.config/telegram-bridge.before-hq-$(date +%F)`.
   Then recreate `~/.config/telegram-bridge/` holding only the peer config of
   step 5. The archive keeps the token copy, store and old relay config for
   rollback; remove the token from it only after the cutover is confirmed.
4. **Install the receiver on hq-bot.** HQ installs the release and its
   service files ([linux-herdr](../getting-started/linux-herdr.md)); the
   **owner** pairs the bot token on hq-bot with
   `python3 telegram_bridge.py setup` (hidden input). The token moves; no one
   else handles it. Then `systemctl --user enable --now telegram-control.service`
   and, with hq-bot's `herdr-relay.json` from "Before the window",
   `systemctl --user enable --now telegram-relay-poll.service` (copied from
   `deploy/`). hq-bot starts with a fresh store: no topics, no bindings.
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
   ([telegram-group](../getting-started/telegram-group.md)): Telegram Control,
   Scheduler 4, Reservations, Lovely and Life, each `/bind` to a folder on
   hq-bot. The bot is already an admin in them. A group no longer needed can
   be removed with `/removegroup`.
8. **Check, then re-link (HQ, then each lead).**
   - On hq-bot: `telegram_control.py status` is healthy;
     `journalctl --user -u telegram-relay-poll -n 20` shows no `watch failed`
     for either peer.
   - One link and one reply per host: a session on hq-bot, on mmc-bot and on
     lovely-bot each runs `herdr-telegram link --name "cutover check"`, gets a
     URL within 30 s (not `queued`), the owner replies in each topic, and the
     reply reaches the session. From the Mac, one `link` and one `text` arrive
     in a "· mac, posts only" topic.
   - Every desk lead runs `herdr-telegram link --lead` (or `desk` does it at
     its next lead start). Any other session links when it next wants a topic.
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
4. Reopen the old topics if wanted: the binding ids are in
   `~/telegram-cutover-closed.json` (`revoked`). On lovely-bot, with the
   owner's OK: `UPDATE surface_bindings SET state='active' WHERE binding_id IN (…)`,
   and reopen each topic in Telegram (topic menu → Reopen topic) or through
   `reopenForumTopic`.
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
| Dropped SSH session mid-request | The peer streams every unanswered request again on the next session; the hub answers a repeat from its `herdr-pull:<peer>:<id>` record instead of running it twice |
| A peer's relay asked for something other than `inspect`, `deliver`, `desk`, `watch`, `answer` | Refused before anything is read ("supports only …"). Inside a `watch` session only `answer` lines are accepted |
| Older hub, new Mac or peer posting through push | Unchanged |
| `alert-owner` from unattended jobs (tooling/owner-alert) | Travels through the same path once that branch is rebased: on a pull peer its request is spooled and watched like any other, and the hub serves it from `PEER_REQUEST_HANDLERS["owner-alert"]` |
| Poller and controller | Separate units. Installing, restarting or stopping `telegram-relay-poll.service` never touches the controller or turns in flight. No schema change; the poller's records are ordinary `controller_state` rows that older code ignores |
