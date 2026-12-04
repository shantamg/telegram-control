# Alert only the owner from an unattended job

`herdr-telegram alert-owner` lets a timer, a cron job or any other process
with no agent and no Herdr terminal send a short message to the owner's
private chat with the bot. It never posts to a group or a topic.

```sh
herdr-telegram alert-owner --key KEY --state down|up [--text TEXT] [--remind-minutes 60]
```

Run it after every check with the check's result. It sends only:

- **down**: the first run that reports `down` for a key;
- **still down**: a reminder at most every `--remind-minutes` (default 60)
  while the key stays down, with the time it has been down;
- **recovered**: the first `up` after an alerted outage, with the outage's
  duration.

Every other run sends nothing. The first run for a key that reports `up`
records it silently. `--text` is optional plain detail (stdin is read when
it is omitted and stdin is not a terminal); it is capped at 500 characters
and sent without Telegram markup.

## Where it goes

- **On the receiver** (the host that holds the bot token and pairing), the
  message is queued in the controller's outbox for the paired private chat.
- **On a peer** whose `herdr-relay.json` names a `hub` (or says
  `"hub_mode": "pull"`, where the alert is spooled for the hub to collect and
  reported as `queued for the hub` if it has not answered in 30 s), it goes to the
  receiver through the same restricted SSH relay as `herdr-telegram text`,
  as the `owner-alert` action. The receiver accepts that action from any
  configured peer, two-way or outbound-only. The request may carry only a
  key, an event id and the text; any other field (a chat id, a parse mode, a
  terminal address) is refused. The receiver always sends to the paired
  private chat (`chat_id`, which must equal `owner_user_id` and be a user,
  not a group), prefixes the peer's name as the relay key identified it, and
  caps the message at 1,000 characters.
- **Anywhere else** it logs one line and exits 0: Telegram is not configured.

## It never fails the timer

Bad arguments exit 2 with usage. Everything else exits 0 and writes one line
to stderr (the journal, under systemd), for example
`alert-owner: example-site down: down queued`. When a message cannot be sent
(Telegram not configured, relay unreachable, rate limited) the key's state
is still recorded but marked as not yet told, so the next run tries again.
Retries reuse the same event id, and the receiver queues an event once, so a
relay call that timed out after the receiver queued it is not sent twice.
A recovery is sent only if the owner was told about the outage.

## Limits

| Limit | Where | Default |
| --- | --- | --- |
| Messages per key per hour | sender | 6 |
| Messages per host per hour, all keys | sender | 20 |
| Messages per peer per hour | receiver | 30 |

State lives in `~/.local/state/telegram-control/owner-alerts/` (or under
`$XDG_STATE_HOME`): one JSON file per key and `.overall.json`. Delete a
key's file to forget it.

## Example: check a website every minute

[`docs/examples/owner-alert/`](../examples/owner-alert/) has a systemd user
service and timer and a small wrapper, `owner-alert-check KEY COMMAND...`,
that runs any check (exit 0 means up) and pipes its last five output lines
into `alert-owner`. To install on a host that already has `herdr-telegram`
and a working relay:

```sh
install -m 755 docs/examples/owner-alert/owner-alert-check ~/.local/bin/
install -D -m 755 path/to/your/check.sh ~/.local/libexec/check-site.sh
install -m 644 docs/examples/owner-alert/site-check.{service,timer} ~/.config/systemd/user/
# Edit ExecStart in site-check.service: the key, the check, its arguments.
systemctl --user daemon-reload
systemctl --user enable --now site-check.timer
loginctl enable-linger "$USER"   # keep user timers running after logout
journalctl --user -u site-check.service -n 20
```

Copy the check out of any checkout, as above, so a branch switch cannot
break it. Keep the check's own run time under the service's
`TimeoutStartSec` (55 s), so runs never overlap.
